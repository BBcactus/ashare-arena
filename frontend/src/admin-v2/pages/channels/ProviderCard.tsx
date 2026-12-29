/**
 * 渠道 Provider 卡（飞书 / 企微）：凭据状态 + 启停开关 + 编辑凭据抽屉。
 *
 * - 凭据只写不回读：抽屉不回填任何已存密钥，只给掩码/占位提示；草稿只活在组件 state；
 * - 编辑 ≥3 字段一律 `FormSheet`（设计文档 §4.2），脏关闭走内建二次确认；
 * - 禁用开关/按钮都给出可见原因（不靠 `title` 当唯一解释）；
 * - 写失败：凭据保存失败留在抽屉内（`adminErrorMessage`），其余走统一错误 toast。
 */
import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import type {
  AdminChannelApp,
  AdminChannelAppTestResult,
  AdminChannelAppWriteBody,
} from "@/lib/admin-api";
import {
  importAdminChannelAppEnv,
  testAdminChannelApp,
  updateAdminChannelApp,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { Field, FormFields, FormSheet } from "../../ui/form-sheet";
import { StatusBadge } from "../../ui/status-badge";
import {
  CHANNEL_CREDENTIAL_SHEET_DESCRIPTION,
  CHANNEL_ENV_INCOMPLETE_HINT,
  CHANNEL_INTERNAL_CALLBACK_HINT,
  CHANNEL_SOURCE_LABEL,
  CHANNEL_STATE_LABEL,
  buildCredentialChanges,
  channelSourceTone,
  channelStateTone,
  credentialDraftDirty,
  credentialFieldPlaceholder,
  isEnvIncomplete,
  missingCredentialLabels,
  testConnectionSuccessToast,
  testDisabledReason,
  toggleDisabledReason,
} from "./channels-model";

export interface ProviderCardProps {
  readonly app: AdminChannelApp;
  /** 平台凭据写权限（`notification:*`）；缺失时卡片只读并给出可见原因。 */
  readonly canManageApps: boolean;
  /** 打开/关闭编辑抽屉时通知页面暂停轮询（设计文档 §5.2）。 */
  readonly onModalOpenChange?: (open: boolean) => void;
}

export function ProviderCard({
  app,
  canManageApps,
  onModalOpenChange,
}: ProviderCardProps) {
  const [editOpen, setEditOpen] = useState(false);
  const [draft, setDraft] = useState<Record<string, string>>({});

  const closeEdit = () => {
    setEditOpen(false);
    setDraft({});
    onModalOpenChange?.(false);
  };

  const save = useAdminMutation<AdminChannelApp, AdminChannelAppWriteBody>({
    mutationFn: (body) => updateAdminChannelApp(app.provider, body),
    invalidates: () => adminInvalidationKeys("channels.updateApp"),
    successToast: () => `${app.label}凭据已保存`,
    toastOnError: false,
    onSuccess: () => closeEdit(),
  });

  const importEnv = useAdminMutation<AdminChannelApp, void>({
    mutationFn: () => importAdminChannelAppEnv(app.provider),
    invalidates: () => adminInvalidationKeys("channels.importAppEnv"),
    successToast: () => `${app.label}凭据已从 .env 导入`,
  });

  const test = useAdminMutation<AdminChannelAppTestResult, void>({
    mutationFn: () => testAdminChannelApp(app.provider),
    invalidates: () => adminInvalidationKeys("channels.testApp"),
    onSuccess: (result) => {
      if (result.ok) {
        toast.success(testConnectionSuccessToast(app.label, result));
      } else {
        toast.error(result.message || "连接失败");
      }
    },
  });

  const toggle = useAdminMutation<AdminChannelApp, boolean>({
    mutationFn: (enabled) => updateAdminChannelApp(app.provider, { enabled }),
    invalidates: () => adminInvalidationKeys("channels.updateApp"),
  });

  const missing = missingCredentialLabels(app);
  const changes = buildCredentialChanges(draft);
  const hasChanges = Object.keys(changes).length > 0;
  const envIncomplete = isEnvIncomplete(app, draft);
  const dirty = credentialDraftDirty(draft);

  const enableReason = toggleDisabledReason(app, {
    canManageApps,
    pending: toggle.isPending,
  });
  const testReason = testDisabledReason(app, {
    canManageApps,
    pending: test.isPending,
  });
  const enableReasonId = `channel-enabled-reason-${app.provider}`;
  const testReasonId = `channel-test-reason-${app.provider}`;

  const openEdit = () => {
    save.reset();
    setDraft({});
    setEditOpen(true);
    onModalOpenChange?.(true);
  };

  const handleEditOpenChange = (next: boolean) => {
    if (next) {
      openEdit();
      return;
    }
    closeEdit();
  };

  return (
    <Card data-slot="channel-provider-card" data-provider={app.provider}>
      <CardHeaderRow>
        <CardTitle className="flex flex-wrap items-center gap-1.5 text-sm">
          {app.label}
          <StatusBadge tone={channelSourceTone(app.source)}>
            {CHANNEL_SOURCE_LABEL[app.source]}
          </StatusBadge>
          <StatusBadge tone={channelStateTone(app.state)}>
            {CHANNEL_STATE_LABEL[app.state]}
          </StatusBadge>
        </CardTitle>
        <div className="flex items-center gap-2">
          <Label
            htmlFor={`channel-enabled-${app.provider}`}
            className="text-xs text-muted-foreground"
          >
            启用
          </Label>
          <Switch
            id={`channel-enabled-${app.provider}`}
            checked={app.enabled}
            disabled={
              !canManageApps || app.source !== "database" || toggle.isPending
            }
            aria-describedby={enableReason ? enableReasonId : undefined}
            onCheckedChange={(enabled) => toggle.mutate(enabled)}
          />
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-2 text-xs">
        {enableReason ? (
          <p
            id={enableReasonId}
            data-slot="channel-enabled-reason"
            className="text-muted-foreground"
          >
            {enableReason}
          </p>
        ) : null}

        <div className="flex items-center justify-between gap-2">
          <span className="text-muted-foreground">App ID</span>
          <span className="break-all text-right font-mono">
            {app.app_id || "—"}
          </span>
        </div>
        <div className="flex items-center justify-between gap-2">
          <span className="text-muted-foreground">密钥</span>
          <span className="break-all text-right font-mono">
            {app.secret_hint ?? "—"}
          </span>
        </div>
        <div className="flex items-start justify-between gap-2">
          <span className="shrink-0 text-muted-foreground">回调 URL</span>
          <span className="flex min-w-0 items-center gap-1">
            <code className="break-all font-mono text-xs">
              {app.callback_url}
            </code>
            <CopyButton
              value={app.callback_url}
              iconOnly
              label="复制回调 URL"
            />
          </span>
        </div>

        {app.callback_url_is_internal ? (
          <StatusBadge tone="warning" className="whitespace-normal">
            {CHANNEL_INTERNAL_CALLBACK_HINT}
          </StatusBadge>
        ) : null}
        {missing.length > 0 ? (
          <p data-slot="channel-missing-credentials" className="text-muted-foreground">
            缺 {missing.join("、")}
          </p>
        ) : null}

        {canManageApps ? (
          <div
            data-slot="channel-provider-actions"
            className="flex flex-wrap items-center gap-2 pt-1"
          >
            <Button size="sm" variant="outline" onClick={openEdit}>
              编辑凭据
            </Button>
            {app.source === "env" ? (
              <Button
                size="sm"
                variant="secondary"
                disabled={importEnv.isPending}
                onClick={() => importEnv.mutate()}
              >
                {importEnv.isPending ? "导入中…" : "导入到界面"}
              </Button>
            ) : null}
            <Button
              size="sm"
              variant="ghost"
              disabled={testReason !== null || test.isPending}
              aria-describedby={testReason ? testReasonId : undefined}
              onClick={() => test.mutate()}
            >
              {test.isPending ? "测试中…" : "测试连接"}
            </Button>
          </div>
        ) : null}

        {canManageApps && testReason ? (
          <p
            id={testReasonId}
            data-slot="channel-test-reason"
            className="text-muted-foreground"
          >
            {testReason}
          </p>
        ) : null}
      </CardContent>

      <FormSheet
        open={editOpen}
        onOpenChange={handleEditOpenChange}
        title={`编辑 ${app.label} 凭据`}
        description={CHANNEL_CREDENTIAL_SHEET_DESCRIPTION}
        submitLabel="保存"
        pendingLabel="保存中…"
        isPending={save.isPending}
        error={save.error ? adminErrorMessage(save.error) : null}
        submitDisabled={!hasChanges || envIncomplete}
        dirty={dirty}
        onSubmit={() => save.mutate(changes)}
      >
        <FormFields>
          {app.credential_fields.map((field) => {
            const id = `channel-cred-${app.provider}-${field.name}`;
            return (
              <Field
                key={field.name}
                label={`${field.label}${field.required ? "" : "（可选）"}`}
                htmlFor={id}
                required={field.required}
              >
                <Input
                  id={id}
                  type={field.secret ? "password" : "text"}
                  autoComplete="off"
                  value={draft[field.name] ?? ""}
                  placeholder={credentialFieldPlaceholder(field, app)}
                  onChange={(event) =>
                    setDraft((current) => ({
                      ...current,
                      [field.name]: event.target.value,
                    }))
                  }
                />
              </Field>
            );
          })}
        </FormFields>
        {envIncomplete ? (
          <p
            data-slot="channel-env-warning"
            className="mt-4 text-xs text-muted-foreground"
          >
            {CHANNEL_ENV_INCOMPLETE_HINT}
          </p>
        ) : null}
      </FormSheet>
    </Card>
  );
}
