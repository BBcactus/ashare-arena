import * as React from "react";
import { Link } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Switch } from "@/components/ui/switch";
import {
  createAdminAgentChannelBinding,
  deleteAdminAgentChannelBinding,
  fetchAdminAgentChannels,
  updateAdminAgentChannelBinding,
  type AdminAgentChannelBinding,
  type AdminAgentChannelBindingPatch,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { v2Path } from "../../../paths";
import { adminInvalidationKeys } from "../../../api/invalidate";
import { qk } from "../../../api/query-keys";
import { useAdminMutation } from "../../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { ConfirmDialog } from "../../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { FormDialog } from "../../../ui/form-dialog";
import { Field } from "../../../ui/field";
import { ErrorState, UpdatingNotice } from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";
import {
  CHANNEL_PROVIDER_STATE_LABEL,
  CHANNEL_REPLY_MODE_OPTIONS,
  CHANNEL_TARGET_HINT,
  CHANNEL_TARGET_TYPE_OPTIONS,
  CHANNEL_UPDATED_TOAST,
  agentChannelFailureMessage,
  channelBindingTargetText,
  channelCreatedToast,
  channelDeletedToast,
  channelDraftTargetReady,
  channelDraftToInput,
  emptyChannelDraft,
  type AgentChannelDraft,
  type ChannelReplyModeValue,
  type ChannelTargetTypeValue,
} from "../agent-model";

const CHANNELS_EMPTY_MESSAGE = "还没绑渠道；配好凭据后点上方「新增绑定」。";

function providerBadgeVariant(
  state: string,
): "default" | "secondary" | "outline" {
  if (state === "enabled") return "default";
  if (state === "configured") return "secondary";
  return "outline";
}

function targetTypeLabel(value: string): string {
  return value === "group" ? "群" : "私聊";
}

/**
 * 消息 / 渠道（旧 `AdminAgentChannelsTab` parity；不改渠道绑定后端语义）。
 *
 * - 渠道接入状态卡片：已配置 → 「新增绑定」（`FormDialog`）；未配置 → 去 `/admin-v2/channels` 配凭据；
 * - 绑定表：回复模式 / 通知 / 启用就地 PATCH；解绑走 `ConfirmDialog`（保留绑定记录，可重新添加）；
 * - 写操作失败就地报错（`adminErrorMessage`），不关表单 / 确认框；
 * - 无 `notification:notification:write` 时只读：隐藏新增 / 解绑、禁用表内控件并标明原因。
 */
export function ChannelsTab({
  agentId,
  canWrite = true,
}: {
  readonly agentId: string;
  readonly canWrite?: boolean;
}) {
  const [draft, setDraft] = React.useState<AgentChannelDraft | null>(null);
  const [removing, setRemoving] = React.useState<AdminAgentChannelBinding | null>(
    null,
  );
  const [createError, setCreateError] = React.useState<string | null>(null);
  const [updateError, setUpdateError] = React.useState<string | null>(null);
  const [removeError, setRemoveError] = React.useState<string | null>(null);

  const query = useQuery({
    queryKey: qk.agents.channels(agentId),
    queryFn: () => fetchAdminAgentChannels(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const create = useAdminMutation<
    { binding: AdminAgentChannelBinding; deactivated_bindings: number },
    AgentChannelDraft
  >({
    mutationFn: (next) =>
      createAdminAgentChannelBinding(agentId, channelDraftToInput(next)),
    invalidates: () =>
      adminInvalidationKeys("agents.createChannelBinding", {
        agentId,
        agentTab: "channels",
      }),
    successToast: (_variables, data) =>
      channelCreatedToast(data.binding.id, data.deactivated_bindings),
    toastOnError: false,
    onSuccess: () => {
      setCreateError(null);
      setDraft(null);
    },
    onError: (error) => setCreateError(agentChannelFailureMessage(error)),
  });

  const update = useAdminMutation<
    { binding: AdminAgentChannelBinding },
    { bindingId: number; patch: AdminAgentChannelBindingPatch }
  >({
    mutationFn: ({ bindingId, patch }) =>
      updateAdminAgentChannelBinding(agentId, bindingId, patch),
    invalidates: () =>
      adminInvalidationKeys("agents.updateChannelBinding", {
        agentId,
        agentTab: "channels",
      }),
    successToast: CHANNEL_UPDATED_TOAST,
    toastOnError: false,
    onSuccess: () => setUpdateError(null),
    onError: (error) => setUpdateError(agentChannelFailureMessage(error)),
  });

  const remove = useAdminMutation<
    { binding: AdminAgentChannelBinding },
    { bindingId: number }
  >({
    mutationFn: ({ bindingId }) =>
      deleteAdminAgentChannelBinding(agentId, bindingId),
    invalidates: () =>
      adminInvalidationKeys("agents.deleteChannelBinding", {
        agentId,
        agentTab: "channels",
      }),
    successToast: (variables) => channelDeletedToast(variables.bindingId),
    toastOnError: false,
    onSuccess: () => {
      setRemoveError(null);
      setRemoving(null);
    },
    onError: (error) => setRemoveError(agentChannelFailureMessage(error)),
  });

  const payload = query.data;
  const bindings = React.useMemo(
    () => payload?.bindings ?? [],
    [payload],
  );
  const providers = React.useMemo(
    () => payload?.providers ?? [],
    [payload],
  );
  const busy = create.isPending || update.isPending || remove.isPending;

  const providerLabel = React.useCallback(
    (provider: string): string =>
      providers.find((item) => item.provider === provider)?.label ?? provider,
    [providers],
  );

  const openCreate = (provider: string) => {
    setCreateError(null);
    setDraft(emptyChannelDraft(provider));
  };

  const closeCreate = React.useCallback(() => {
    setCreateError(null);
    setDraft(null);
  }, []);

  const openRemove = (binding: AdminAgentChannelBinding) => {
    setRemoveError(null);
    setRemoving(binding);
  };

  const closeRemove = React.useCallback(() => {
    setRemoveError(null);
    setRemoving(null);
  }, []);

  const patchBinding = (
    bindingId: number,
    patch: AdminAgentChannelBindingPatch,
  ) => {
    setUpdateError(null);
    update.mutate({ bindingId, patch });
  };

  const columns = React.useMemo<
    readonly DataTableColumn<AdminAgentChannelBinding>[]
  >(
    () => {
      const base: DataTableColumn<AdminAgentChannelBinding>[] = [
      {
        id: "provider",
        header: "渠道",
        cell: (binding) => providerLabel(binding.provider),
      },
      {
        id: "target",
        header: "目标",
        cell: (binding) => (
          <div className="min-w-0">
            <div className="break-all">{channelBindingTargetText(binding)}</div>
            {binding.external_name ? (
              <div className="font-mono text-[11px] text-muted-foreground">
                {binding.external_id_masked}
              </div>
            ) : null}
          </div>
        ),
      },
      {
        id: "target_type",
        header: "类型",
        cell: (binding) => (
          <Badge variant="outline">{targetTypeLabel(binding.target_type)}</Badge>
        ),
      },
      {
        id: "reply_mode",
        header: "回复",
        cell: (binding) => (
          <SegmentedControl<ChannelReplyModeValue>
            options={CHANNEL_REPLY_MODE_OPTIONS.map((option) => ({
              ...option,
              disabled: busy || !canWrite,
            }))}
            value={
              (binding.reply_mode as ChannelReplyModeValue | undefined) ??
              "mirror"
            }
            onValueChange={(value) =>
              patchBinding(binding.id, { reply_mode: value })
            }
          />
        ),
      },
      {
        id: "notify",
        header: "通知",
        cell: (binding) => (
          <Switch
            checked={binding.notify}
            disabled={busy || !canWrite}
            aria-describedby={canWrite ? undefined : "agent-channels-readonly"}
            aria-label={binding.notify ? "关闭通知" : "开启通知"}
            onCheckedChange={(checked) =>
              patchBinding(binding.id, { notify: checked })
            }
          />
        ),
      },
      {
        id: "enabled",
        header: "启用",
        cell: (binding) => (
          <Switch
            checked={binding.enabled}
            disabled={busy || !canWrite}
            aria-describedby={canWrite ? undefined : "agent-channels-readonly"}
            aria-label={binding.enabled ? "停用绑定" : "启用绑定"}
            onCheckedChange={(checked) =>
              patchBinding(binding.id, { enabled: checked })
            }
          />
        ),
      },
      ];
      if (canWrite) {
        base.push({
          id: "unbind",
          header: "解绑",
          align: "right",
          cell: (binding) => (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="解绑"
              disabled={busy}
              onClick={() => openRemove(binding)}
            >
              <Trash2 aria-hidden="true" />
            </Button>
          ),
        });
      }
      return base;
    },
    // patchBinding 捕获 update.mutate（引用稳定）；busy / providerLabel / canWrite 变化时重建。
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [busy, providerLabel, canWrite],
  );

  const staleError = query.error && payload ? query.error : null;
  const updating = query.isFetching && Boolean(payload);
  const draftTargetType: ChannelTargetTypeValue = draft?.target_type ?? "user";

  return (
    <div className="space-y-4" data-slot="agent-channels-tab">
      {providers.length > 0 ? (
        <div className="grid gap-3 sm:grid-cols-2">
          {providers.map((provider) => {
            const stateLabel =
              CHANNEL_PROVIDER_STATE_LABEL[provider.state] ?? provider.state;
            return (
              <Card key={provider.provider}>
                <CardContent className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <span className="truncate text-sm font-medium">
                      {provider.label}
                    </span>
                    <Badge variant={providerBadgeVariant(provider.state)}>
                      {stateLabel}
                    </Badge>
                  </div>
                  {provider.configured && canWrite ? (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      onClick={() => openCreate(provider.provider)}
                    >
                      新增绑定
                    </Button>
                  ) : provider.configured ? null : (
                    <Button variant="outline" size="sm" asChild>
                      <Link to={v2Path("channels")}>去配置</Link>
                    </Button>
                  )}
                </CardContent>
              </Card>
            );
          })}
        </div>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5">
            绑定
            {payload ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {bindings.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {canWrite ? null : (
            <p
              id="agent-channels-readonly"
              className="text-xs text-muted-foreground"
            >
              只读：缺少 notification:notification:write 权限。
            </p>
          )}
          {updateError ? (
            <ErrorState inline message={updateError} />
          ) : null}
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
          <DataTable<AdminAgentChannelBinding>
            columns={columns}
            rows={bindings}
            rowKey={(binding) => binding.id}
            isLoading={query.isLoading && !payload}
            error={payload ? undefined : (query.error ?? undefined)}
            isEmpty={Boolean(payload) && bindings.length === 0}
            empty={{ message: CHANNELS_EMPTY_MESSAGE }}
            onRetry={() => {
              void query.refetch();
            }}
            caption="渠道绑定"
            unit="条"
          />
        </CardContent>
      </Card>

      <FormDialog
        open={draft !== null}
        onOpenChange={(open) => {
          if (!open) closeCreate();
        }}
        title={`新增绑定 · ${draft ? providerLabel(draft.provider) : ""}`}
        submitLabel="保存"
        isPending={create.isPending}
        submitDisabled={!channelDraftTargetReady(draft)}
        error={createError}
        dirty={
          draft !== null &&
          (draft.target_id !== "" || draft.external_name !== "")
        }
        onCancel={closeCreate}
        onSubmit={() => {
          if (draft) create.mutate(draft);
        }}
      >
        <div className="space-y-1.5">
          <Label>目标类型</Label>
          <SegmentedControl<ChannelTargetTypeValue>
            options={CHANNEL_TARGET_TYPE_OPTIONS}
            value={draftTargetType}
            onValueChange={(value) =>
              setDraft((prev) =>
                prev ? { ...prev, target_type: value } : prev,
              )
            }
          />
        </div>
        <Field
          label={draftTargetType === "group" ? "chat_id" : "open_id"}
          htmlFor="channel-target-id"
        >
          <Input
            id="channel-target-id"
            value={draft?.target_id ?? ""}
            placeholder={CHANNEL_TARGET_HINT[draftTargetType]}
            onChange={(event) =>
              setDraft((prev) =>
                prev ? { ...prev, target_id: event.target.value } : prev,
              )
            }
          />
        </Field>
        <Field label="名称" htmlFor="channel-target-name">
          <Input
            id="channel-target-name"
            value={draft?.external_name ?? ""}
            placeholder="列表里显示的名字（可留空）"
            onChange={(event) =>
              setDraft((prev) =>
                prev ? { ...prev, external_name: event.target.value } : prev,
              )
            }
          />
        </Field>
        <div className="space-y-1.5">
          <Label>回复</Label>
          <SegmentedControl<ChannelReplyModeValue>
            options={CHANNEL_REPLY_MODE_OPTIONS}
            value={draft?.reply_mode ?? "mirror"}
            onValueChange={(value) =>
              setDraft((prev) =>
                prev ? { ...prev, reply_mode: value } : prev,
              )
            }
          />
        </div>
        <div className="flex items-center justify-between gap-3 border-t pt-3">
          <Label htmlFor="channel-enabled" className="text-sm font-medium">
            启用
          </Label>
          <Switch
            id="channel-enabled"
            checked={draft?.enabled ?? true}
            onCheckedChange={(checked) =>
              setDraft((prev) =>
                prev ? { ...prev, enabled: checked } : prev,
              )
            }
          />
        </div>
      </FormDialog>

      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => {
          if (!open && !remove.isPending) closeRemove();
        }}
        title="解绑这个渠道？"
        impact={
          removing ? (
            <>
              <p className="font-medium text-foreground">
                {providerLabel(removing.provider)} ·{" "}
                {channelBindingTargetText(removing)}
              </p>
              <p className="mt-1">
                该 agent 不再从这里收发消息；绑定记录保留，可重新添加。
              </p>
            </>
          ) : null
        }
        confirmLabel="解绑"
        pendingLabel="解绑中…"
        tone="danger"
        isPending={remove.isPending}
        error={removeError}
        onConfirm={() => {
          if (removing) remove.mutate({ bindingId: removing.id });
        }}
      />
    </div>
  );
}
