/**
 * 配置项回滚确认弹窗（T1.4）：`ConfirmDialog`。
 *
 * 危险操作写清「失去/保留」：目标值（将恢复到的版本值）与目标版本号可见；
 * 回滚原因必填（后端 1..200，写审计）；409 不关弹窗并提示刷新。
 */
import * as React from "react";
import type { AdminConfigEntry, AdminConfigVersion } from "@/lib/admin-api";
import { rollbackAdminConfig } from "@/lib/admin-api";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import {
  CONFIG_CONFLICT_MESSAGE,
  configEntryName,
  configRollbackFailureMessage,
  configRolledBackToast,
  configScopeLabel,
  formatConfigValue,
} from "./config-model";

export interface ConfigRollbackTarget {
  readonly entry: AdminConfigEntry;
  readonly version: AdminConfigVersion;
}

export interface ConfigRollbackDialogProps {
  readonly target: ConfigRollbackTarget | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onRolledBack: (
    updated: AdminConfigEntry,
    target: ConfigRollbackTarget,
  ) => void | Promise<void>;
}

interface ConfigRollbackVariables {
  readonly target: ConfigRollbackTarget;
  readonly reason: string;
}

export function ConfigRollbackDialog({
  target,
  onOpenChange,
  onRolledBack,
}: ConfigRollbackDialogProps) {
  const [error, setError] = React.useState<string | null>(null);

  const targetKey = target
    ? `${target.entry.key}@${target.entry.scope}@v${target.version.version}`
    : null;

  React.useEffect(() => {
    setError(null);
  }, [targetKey]);

  const mutation = useAdminMutation<AdminConfigEntry, ConfigRollbackVariables>({
    mutationFn: (vars) =>
      rollbackAdminConfig(vars.target.entry.key, {
        version: vars.target.version.version,
        old_value: vars.target.entry.value,
        scope: vars.target.entry.scope,
        reason: vars.reason,
      }),
    invalidates: (vars) =>
      adminInvalidationKeys("config.rollback", {
        configKey: vars.target.entry.key,
      }),
    successToast: (vars) =>
      configRolledBackToast(
        configEntryName(vars.target.entry.key),
        vars.target.version.version,
      ),
    toastOnError: false,
    onSuccess: async (updated, vars) => {
      await onRolledBack(updated, vars.target);
    },
    onError: (cause) => {
      setError(configRollbackFailureMessage(cause));
    },
    onConflict: () => {
      setError(CONFIG_CONFLICT_MESSAGE);
    },
  });

  const title = target
    ? `回滚到 v${target.version.version}`
    : "回滚配置";

  const impact = target ? (
    <div className="space-y-2">
      <p>
        回滚会把「{configEntryName(target.entry.key)}」（
        {configScopeLabel(target.entry.scope)}
        ）的当前值改回 v{target.version.version} 的目标值，并写一条新的审计记录；历史版本仍保留，可再次回滚。
      </p>
      <div className="space-y-1">
        <p className="font-medium text-foreground">
          目标值（v{target.version.version}）
        </p>
        <code className="block max-h-48 overflow-auto whitespace-pre-wrap break-all rounded-md border p-2 font-mono text-xs text-foreground">
          {formatConfigValue(target.version.new_value)}
        </code>
      </div>
    </div>
  ) : (
    "选择要回滚的版本。"
  );

  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) {
          setError(null);
          onOpenChange(false);
        }
      }}
      title={title}
      impact={impact}
      confirmLabel="确认回滚"
      tone="danger"
      requireReason
      reasonLabel="回滚原因"
      pendingLabel="回滚中…"
      isPending={mutation.isPending}
      error={error}
      onConfirm={({ reason }) => {
        const trimmed = reason.trim();
        if (!target || !trimmed || mutation.isPending) return;
        setError(null);
        mutation.mutate({ target, reason: trimmed });
      }}
    />
  );
}

