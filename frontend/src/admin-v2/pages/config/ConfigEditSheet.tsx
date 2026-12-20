/**
 * 配置项编辑抽屉（T1.4）：`FormSheet` + 文本/JSON 等宽编辑 + 乐观锁 409 保留草稿。
 *
 * 409 契约（设计文档 §5.1）：
 * - 表单不关闭，用户填的新值/类型/说明/原因原样保留；
 * - footer 上方就地提示「配置已被他人修改，请刷新后重试」；
 * - 提供「重新加载最新值」按钮，只有点击后才用最新值覆盖表单并更新 `old_value`。
 */
import * as React from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { AdminConfigEntry, ConfigValueType } from "@/lib/admin-api";
import { updateAdminConfig } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { CONFIG_VALUE_TYPE_LABEL, labelOf } from "@/lib/labels";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { Field, FormFields, FormSheet } from "../../ui/form-sheet";
import {
  CONFIG_VALUE_TYPES,
  configEntryName,
  configSaveFailureMessage,
  configScopeLabel,
  configSavedToast,
  formatConfigValue,
  validateConfigEditValue,
} from "./config-model";
import {
  EMPTY_CONFIG_EDIT_FORM,
  configEditFormFromEntry,
  configEditFormIsDirty,
  configEditFormReducer,
} from "./config-edit-form";

export interface ConfigUpdateVariables {
  readonly key: string;
  readonly value: unknown;
  readonly valueType: ConfigValueType;
  readonly oldValue: unknown;
  readonly scope: string;
  readonly description?: string;
  readonly reason?: string;
}

export interface ConfigEditSheetProps {
  readonly open: boolean;
  readonly entry: AdminConfigEntry | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onSaved: (
    updated: AdminConfigEntry,
    vars: ConfigUpdateVariables,
  ) => void | Promise<void>;
  /** 点「重新加载最新值」时由页面重新拉取并返回同 key+scope 的最新行。 */
  readonly reloadLatest: (entry: AdminConfigEntry) => Promise<AdminConfigEntry | null>;
}

export function ConfigEditSheet({
  open,
  entry,
  onOpenChange,
  onSaved,
  reloadLatest,
}: ConfigEditSheetProps) {
  const [state, dispatch] = React.useReducer(
    configEditFormReducer,
    entry,
    (seed): ReturnType<typeof configEditFormFromEntry> =>
      seed ? configEditFormFromEntry(seed) : EMPTY_CONFIG_EDIT_FORM,
  );
  const [isReloading, setIsReloading] = React.useState(false);
  const wasOpenRef = React.useRef(false);

  const resetKeyRef = React.useRef(`${state.key}@${state.scope}`);
  resetKeyRef.current = `${state.key}@${state.scope}`;

  React.useEffect(() => {
    const target = entry ? `${entry.key}@${entry.scope}` : null;
    const opened = open && entry !== null;
    const shouldReset =
      opened &&
      (!wasOpenRef.current || resetKeyRef.current !== target);
    if (shouldReset && entry) {
      dispatch({ type: "reset", entry });
    }
    wasOpenRef.current = open;
  }, [open, entry]);

  const mutation = useAdminMutation<AdminConfigEntry, ConfigUpdateVariables>({
    mutationFn: (vars) =>
      updateAdminConfig(vars.key, {
        value: vars.value,
        value_type: vars.valueType,
        old_value: vars.oldValue,
        scope: vars.scope,
        description: vars.description,
        reason: vars.reason,
      }),
    invalidates: (vars) =>
      adminInvalidationKeys("config.update", { configKey: vars.key }),
    successToast: (vars) => configSavedToast(configEntryName(vars.key)),
    toastOnError: false,
    onSuccess: async (updated, vars) => {
      await onSaved(updated, vars);
      onOpenChange(false);
    },
    onError: (error) => {
      dispatch({ type: "failed", message: configSaveFailureMessage(error) });
    },
    onConflict: () => {
      dispatch({ type: "conflict" });
    },
  });

  const valueCheck = validateConfigEditValue(state.valueText, state.valueType);
  const dirty = configEditFormIsDirty(state);
  const title = entry ? configEntryName(entry.key) : "编辑配置";

  const handleSubmit = () => {
    if (!entry || mutation.isPending || !valueCheck.ok) return;
    dispatch({ type: "clear-error" });
    mutation.mutate({
      key: entry.key,
      value: valueCheck.value,
      valueType: state.valueType,
      oldValue: state.oldValue,
      scope: entry.scope,
      description: state.description.trim() || undefined,
      reason: state.reason.trim() || undefined,
    });
  };

  const handleReloadLatest = async () => {
    if (!entry || isReloading) return;
    setIsReloading(true);
    try {
      const latest = await reloadLatest(entry);
      if (latest) {
        dispatch({ type: "reload-latest", entry: latest });
      } else {
        dispatch({
          type: "failed",
          message: "未找到最新的配置项，请关闭表单后刷新列表重试",
        });
      }
    } catch (error) {
      dispatch({
        type: "failed",
        message: `重新加载失败：${adminErrorMessage(error)}`,
      });
    } finally {
      setIsReloading(false);
    }
  };

  return (
    <FormSheet
      open={open && entry !== null}
      onOpenChange={(next) => {
        if (!next) onOpenChange(false);
      }}
      title={title}
      description={
        entry
          ? `作用范围：${configScopeLabel(entry.scope)} · 保存即热更新并写审计`
          : undefined
      }
      submitLabel="保存"
      pendingLabel="保存中…"
      isPending={mutation.isPending}
      error={state.error}
      errorAction={
        state.conflict ? (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="ml-2 h-7 px-2 text-xs"
            disabled={isReloading || mutation.isPending}
            onClick={() => {
              void handleReloadLatest();
            }}
          >
            {isReloading ? "正在加载最新值…" : "重新加载最新值"}
          </Button>
        ) : undefined
      }
      submitDisabled={!valueCheck.ok || isReloading}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      {entry ? (
        <FormFields>
          <div className="space-y-1.5">
            <Label htmlFor="config-old-value">旧值</Label>
            <pre
              id="config-old-value"
              className="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-md border p-2 font-mono text-xs"
            >
              {formatConfigValue(state.oldValue)}
            </pre>
          </div>

          <Field
            label="新值（JSON）"
            htmlFor="config-value"
            required
            error={valueCheck.ok ? undefined : valueCheck.message}
          >
            <Textarea
              id="config-value"
              rows={6}
              spellCheck={false}
              className="font-mono text-xs"
              value={state.valueText}
              onChange={(event) =>
                dispatch({ type: "set-value", value: event.target.value })
              }
            />
          </Field>

          <div
            className="space-y-1.5"
            role="group"
            aria-labelledby="config-value-type-label"
          >
            <span
              id="config-value-type-label"
              className="text-sm font-medium"
            >
              值类型
            </span>
            <div className="flex flex-wrap gap-1.5">
              {CONFIG_VALUE_TYPES.map((type) => (
                <Button
                  key={type}
                  type="button"
                  size="sm"
                  variant={state.valueType === type ? "secondary" : "ghost"}
                  aria-pressed={state.valueType === type}
                  onClick={() => dispatch({ type: "set-type", valueType: type })}
                >
                  {labelOf(CONFIG_VALUE_TYPE_LABEL, type)}
                </Button>
              ))}
            </div>
          </div>

          <Field label="说明" htmlFor="config-desc">
            <Input
              id="config-desc"
              maxLength={500}
              value={state.description}
              onChange={(event) =>
                dispatch({ type: "set-description", value: event.target.value })
              }
            />
          </Field>

          <Field label="变更原因" htmlFor="config-reason">
            <Input
              id="config-reason"
              maxLength={200}
              placeholder="可留空"
              value={state.reason}
              onChange={(event) =>
                dispatch({ type: "set-reason", value: event.target.value })
              }
            />
          </Field>
        </FormFields>
      ) : null}
    </FormSheet>
  );
}
