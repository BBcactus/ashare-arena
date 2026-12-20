import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  updateAdminDatasource,
  type AdminDatasourceItem,
  type AdminDatasourceUpdateInput,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { cn } from "@/lib/utils";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { asyncErrorRequestId } from "../../ui/async-content";
import { Field } from "../../ui/field";
import { FormFields, FormSheet } from "../../ui/form-sheet";
import { StatusBadge } from "../../ui/status-badge";
import { v2Path } from "../../paths";
import {
  buildDatasourcePayload,
  draftOf,
  formatParamValue,
  formatSeconds,
  PARAM_LABELS,
  sourceName,
  toggleDegradationOption,
  validateDatasourceDraft,
  type DatasourceDraft,
  type DatasourceDraftChange,
} from "./datasource-model";

/**
 * 端点参数编辑抽屉（T1.6）。
 *
 * 旧页的「编辑 Dialog → 确认 Dialog → 结果 Dialog」串行收敛为：
 * FormSheet 填参数 → ConfirmDialog 汇总 diff 确认 → 结果留在 Sheet 内结果区（成功/失败 + request_id + 审计入口）。
 * 失败（含 409 乐观锁冲突）不关闭 Sheet、不清空草稿。
 */

export interface EndpointEditSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly item: AdminDatasourceItem | null;
}

interface EditResult {
  readonly ok: boolean;
  readonly message: string;
  readonly requestId?: string;
}

interface UpdateVariables {
  readonly item: AdminDatasourceItem;
  readonly payload: AdminDatasourceUpdateInput;
  readonly changes: readonly DatasourceDraftChange[];
}

export function EndpointEditSheet({
  open,
  onOpenChange,
  item,
}: EndpointEditSheetProps) {
  // baseline 是当前 Sheet 的对比基准：
  // - 打开时取传入 item（生效值/已存值/可编辑字段/limits 全来自这里）；
  // - 保存成功后立刻换成接口返回的新行，不等父级列表 refetch，避免 diff 反向闪动；
  // - 保存失败（含 409）不改 baseline，草稿与原因保留。
  const [baseline, setBaseline] = useState<AdminDatasourceItem | null>(item);
  const [draft, setDraft] = useState<DatasourceDraft | null>(
    item ? draftOf(item) : null,
  );
  const [reason, setReason] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [result, setResult] = useState<EditResult | null>(null);

  useEffect(() => {
    if (open && item) {
      setBaseline(item);
      setDraft(draftOf(item));
      setReason("");
      setConfirmOpen(false);
      setFormError(null);
      setResult(null);
    }
    if (!open) {
      setBaseline(null);
      setDraft(null);
      setReason("");
      setConfirmOpen(false);
      setFormError(null);
      setResult(null);
    }
    // 只在打开或切换端点时重置草稿；保存成功后的 refetch 不重置正在展示的结果区。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, item?.id]);

  const update = useAdminMutation<
    AdminDatasourceItem & { changed?: string[] },
    UpdateVariables
  >({
    mutationFn: ({ item: target, payload }) =>
      updateAdminDatasource(target.id, payload),
    invalidates: (vars) =>
      adminInvalidationKeys("datasources.updateEndpoint", {
        datasourceId: vars.item.id,
      }),
    successToast: (vars, data) =>
      `已保存「${vars.item.description || data.description || vars.item.id}」的参数`,
    toastOnError: false,
    onSuccess: (data, vars) => {
      setConfirmOpen(false);
      setBaseline(data);
      setDraft(draftOf(data));
      setReason("");
      setResult({
        ok: true,
        message: `已保存 ${vars.changes.length} 项变更（下次调度按新参数执行）`,
      });
    },
    onError: (error) => {
      setConfirmOpen(false);
      setResult({
        ok: false,
        message: adminErrorMessage(error),
        requestId: asyncErrorRequestId(error),
      });
    },
  });

  const changes = useMemo(() => {
    if (!baseline || !draft) return [];
    return buildDatasourcePayload(baseline, draft).changes;
  }, [baseline, draft]);

  const errors = useMemo(() => {
    if (!baseline || !draft) {
      return { interval_seconds: null, timeout_ms: null, at: null, any: false };
    }
    return validateDatasourceDraft(baseline, draft);
  }, [baseline, draft]);

  const dirty = changes.length > 0;
  const submitDisabled = !dirty || errors.any || update.isPending;

  const patchDraft = (patch: Partial<DatasourceDraft>) => {
    setDraft((prev) => (prev ? { ...prev, ...patch } : prev));
    setFormError(null);
    if (result) setResult(null);
  };

  const toggleChain = (code: string) => {
    if (!draft || !item) return;
    const options = item.limits?.degradation?.options ?? [];
    patchDraft({
      degradation: toggleDegradationOption(draft.degradation, code, options),
    });
  };

  const handleSubmit = () => {
    if (!item || !draft) return;
    if (errors.any) {
      setFormError(
        errors.interval_seconds ?? errors.timeout_ms ?? errors.at ?? "参数校验未通过",
      );
      return;
    }
    if (changes.length === 0) {
      setFormError("没有改动");
      return;
    }
    setFormError(null);
    setConfirmOpen(true);
  };

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      setConfirmOpen(false);
      setResult(null);
      setFormError(null);
    }
    onOpenChange(next);
  };

  if (!item || !baseline || !draft) {
    return null;
  }

  const editable = baseline.editable ?? [];
  const intervalLimit = baseline.limits?.interval_seconds;
  const timeoutLimit = baseline.limits?.timeout_ms;
  const atLimit = baseline.limits?.at;
  const degradationOptions = baseline.limits?.degradation?.options ?? [];
  const enabledKey = baseline.config_keys?.enabled ?? `collection.${baseline.id}`;

  return (
    <>
      <FormSheet
        open={open}
        onOpenChange={handleOpenChange}
        title={item.description}
        description={<span className="font-mono text-xs">{enabledKey}</span>}
        submitLabel="保存"
        pendingLabel="保存中…"
        isPending={update.isPending}
        submitDisabled={submitDisabled}
        error={formError}
        dirty={dirty}
        onSubmit={handleSubmit}
      >
        <FormFields>
          {result ? (
            <Alert
              data-slot="endpoint-edit-result"
              variant={result.ok ? "default" : "destructive"}
            >
              <AlertTitle className="flex flex-wrap items-center gap-2">
                <StatusBadge tone={result.ok ? "success" : "danger"}>
                  {result.ok ? "已保存" : "保存失败"}
                </StatusBadge>
                <span>{result.message}</span>
              </AlertTitle>
              <AlertDescription className="mt-1 space-y-1">
                {result.requestId ? (
                  <p className="font-mono text-xs">请求 ID：{result.requestId}</p>
                ) : null}
                <p className="text-xs">
                  <Link
                    to={v2Path("audit")}
                    className="text-primary underline-offset-2 hover:underline"
                  >
                    查看审计记录
                  </Link>
                </p>
              </AlertDescription>
            </Alert>
          ) : null}

          {editable.includes("enabled") ? (
            <div className="flex items-center justify-between gap-3">
              <div className="space-y-0.5">
                <label
                  htmlFor="ds-enabled"
                  className="text-sm font-medium leading-none"
                >
                  启用
                </label>
                <p className="text-xs text-muted-foreground">
                  默认值：{item.defaults.enabled ? "开启" : "关闭"}
                </p>
              </div>
              <div className="flex items-center gap-2">
                <Switch
                  id="ds-enabled"
                  checked={draft.enabled}
                  onCheckedChange={(checked) => patchDraft({ enabled: checked })}
                  aria-label="启用端点"
                />
                <StatusBadge tone={draft.enabled ? "running" : "warning"}>
                  {draft.enabled ? "运行中" : "已暂停"}
                </StatusBadge>
              </div>
            </div>
          ) : null}

          {editable.includes("interval_seconds") ? (
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <div className="text-sm font-medium leading-none">当前间隔</div>
                <div className="flex h-9 items-center text-sm tabular-nums">
                  {formatSeconds(item.effective.interval_seconds)}
                  <span className="ml-2 text-xs text-muted-foreground">
                    下限 {formatSeconds(intervalLimit?.min)}
                  </span>
                </div>
              </div>
              <Field
                label="间隔（秒）"
                hint={intervalLimit?.reason}
                error={errors.interval_seconds}
              >
                <Input
                  type="number"
                  min={intervalLimit?.min}
                  value={draft.interval_seconds}
                  onChange={(event) =>
                    patchDraft({ interval_seconds: Number(event.target.value) })
                  }
                />
              </Field>
            </div>
          ) : null}

          {editable.includes("at") ? (
            <Field
              label="时点"
              hint={
                atLimit?.min || atLimit?.max
                  ? `允许区间 ${atLimit?.min ?? "—"}–${atLimit?.max ?? "当日收盘后"}`
                  : undefined
              }
              error={errors.at}
            >
              <Input
                type="time"
                min={atLimit?.min}
                max={atLimit?.max}
                value={draft.at}
                onChange={(event) => patchDraft({ at: event.target.value })}
              />
            </Field>
          ) : null}

          <div className="grid gap-3 sm:grid-cols-2">
            {editable.includes("timeout_ms") ? (
              <Field
                label="超时（毫秒）"
                hint={
                  timeoutLimit?.min !== undefined || timeoutLimit?.max !== undefined
                    ? `允许区间 ${timeoutLimit?.min ?? "—"}–${
                        timeoutLimit?.max ?? "—"
                      } 毫秒`
                    : undefined
                }
                error={errors.timeout_ms}
              >
                <Input
                  type="number"
                  min={timeoutLimit?.min}
                  max={timeoutLimit?.max}
                  value={draft.timeout_ms}
                  onChange={(event) =>
                    patchDraft({ timeout_ms: Number(event.target.value) })
                  }
                />
              </Field>
            ) : null}
            {editable.includes("max_retries") ? (
              <Field
                label="重试次数"
                hint={
                  item.limits?.max_retries?.min !== undefined ||
                  item.limits?.max_retries?.max !== undefined
                    ? `允许区间 ${item.limits?.max_retries?.min ?? "—"}–${
                        item.limits?.max_retries?.max ?? "—"
                      }`
                    : undefined
                }
              >
                <Input
                  type="number"
                  value={draft.max_retries}
                  onChange={(event) =>
                    patchDraft({ max_retries: Number(event.target.value) })
                  }
                />
              </Field>
            ) : null}
          </div>

          {editable.includes("degradation") && degradationOptions.length > 0 ? (
            <Field
              label="降级链"
              hint="顺序按数据源固定顺序，只决定在不在链上"
            >
              <div
                role="group"
                aria-label="降级链"
                className="flex flex-wrap items-center gap-1"
              >
                <StatusBadge tone="neutral">{item.source_label}</StatusBadge>
                {degradationOptions.map((code) => {
                  const selected = draft.degradation.includes(code);
                  return (
                    <Button
                      key={code}
                      type="button"
                      size="sm"
                      variant={selected ? "secondary" : "ghost"}
                      aria-pressed={selected}
                      onClick={() => toggleChain(code)}
                    >
                      {sourceName(code)}
                    </Button>
                  );
                })}
              </div>
            </Field>
          ) : null}

          <Field label="变更原因（可选）">
            <Input
              value={reason}
              maxLength={200}
              placeholder="可留空"
              onChange={(event) => {
                setReason(event.target.value);
                if (result) setResult(null);
              }}
            />
          </Field>

          {changes.length > 0 ? (
            <div
              data-slot="endpoint-edit-diff"
              className="rounded-md border p-2 text-xs"
            >
              {changes.map((change) => (
                <div
                  key={change.param}
                  className="flex items-center justify-between gap-2 py-0.5"
                >
                  <span className="text-muted-foreground">
                    {PARAM_LABELS[change.param]}
                  </span>
                  <span className={cn("font-mono tabular-nums")}>
                    {formatParamValue(change.param, change.from)} →{" "}
                    {formatParamValue(change.param, change.to)}
                  </span>
                </div>
              ))}
            </div>
          ) : null}
        </FormFields>
      </FormSheet>

      <ConfirmDialog
        open={confirmOpen && open}
        onOpenChange={(next) => {
          if (!next && update.isPending) return;
          setConfirmOpen(next);
        }}
        title={`确认修改 ${item.description}`}
        impact={
          <div className="space-y-2">
            <p>保存后立即生效并写审计，下次调度按新参数执行。</p>
            <ul className="space-y-0.5 text-xs">
              {changes.map((change) => (
                <li key={change.param}>
                  <span className="text-muted-foreground">
                    {PARAM_LABELS[change.param]}：
                  </span>
                  <span className="font-mono tabular-nums">
                    {formatParamValue(change.param, change.from)} →{" "}
                    {formatParamValue(change.param, change.to)}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        }
        confirmLabel="确认保存"
        pendingLabel="保存中…"
        isPending={update.isPending}
        onConfirm={() => {
          const payload = buildDatasourcePayload(baseline, draft);
          if (payload.changes.length === 0) {
            setConfirmOpen(false);
            setFormError("没有改动");
            return;
          }
          update.mutate({
            item: baseline,
            changes: payload.changes,
            payload: {
              params: payload.params,
              old: payload.old,
              ...(reason.trim() ? { reason: reason.trim() } : {}),
            },
          });
        }}
      />
    </>
  );
}
