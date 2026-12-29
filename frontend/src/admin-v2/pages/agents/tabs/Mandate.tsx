import * as React from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  updateAdminAgentMandate,
  type AdminAgentDetail,
  type AdminAgentMandate,
  type AdminAgentMandateInput,
} from "@/lib/admin-api";
import { adminInvalidationKeys } from "../../../api/invalidate";
import { useAdminMutation } from "../../../api/use-admin-mutation";
import { Field } from "../../../ui/field";
import { ErrorState } from "../../../ui/states";
import {
  agentMandateFailureMessage,
  agentMandateSavedToast,
  mandateFormEquals,
  mandateFormFromDetail,
  validateMandateForm,
  type MandateFieldErrors,
  type MandateFormValues,
} from "../agent-model";

/**
 * 风控 / 权限边界（PATCH `/admin/agents/:id/mandate`，parity #8）。
 *
 * - 页面内是比例口径（0~1），输入框按百分比（0~100）编辑，提交时除回 100；
 * - 只提交 4 条边界，非法值就地字段级报错（不提交、不发请求）；
 * - 409 保留输入并在卡内展示冲突文案（不关表单）；保存成功 toast 并回填服务端值；
 * - 未改动时保存按钮禁用，避免发空 PATCH；
 * - 无 `risk:mandate:write` 时只读：隐藏保存、输入框禁用并标明原因。
 */
export function MandateTab({
  detail,
  canWrite = true,
}: {
  readonly detail: AdminAgentDetail;
  readonly canWrite?: boolean;
}) {
  const serverForm = React.useMemo(
    () => mandateFormFromDetail(detail.mandate),
    [detail.mandate],
  );
  const [form, setForm] = React.useState<MandateFormValues>(serverForm);
  const [baseline, setBaseline] = React.useState<MandateFormValues>(serverForm);
  const [showErrors, setShowErrors] = React.useState(false);
  const [saveError, setSaveError] = React.useState<string | null>(null);

  React.useEffect(() => {
    setForm(serverForm);
    setBaseline(serverForm);
    setShowErrors(false);
  }, [serverForm]);

  const mutation = useAdminMutation<AdminAgentMandate, AdminAgentMandateInput>({
    mutationFn: (input) => updateAdminAgentMandate(detail.id, input),
    invalidates: () =>
      adminInvalidationKeys("agents.updateMandate", { agentId: detail.id }),
    successToast: agentMandateSavedToast(detail.name),
    toastOnError: false,
    onSuccess: (data) => {
      const nextForm = mandateFormFromDetail(data);
      setForm(nextForm);
      setBaseline(nextForm);
      setShowErrors(false);
      setSaveError(null);
    },
    onError: (error) => {
      setSaveError(agentMandateFailureMessage(error));
    },
  });

  const validation = validateMandateForm(form);
  const errors: MandateFieldErrors =
    showErrors && !validation.ok ? validation.errors : {};
  const dirty = !mandateFormEquals(form, baseline);

  const updateField = (key: keyof MandateFormValues, value: string) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    setSaveError(null);
  };

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canWrite) return;
    const result = validateMandateForm(form);
    if (!result.ok) {
      setShowErrors(true);
      return;
    }
    setShowErrors(false);
    setSaveError(null);
    mutation.mutate(result.input);
  };

  return (
    <Card data-slot="agent-mandate-tab">
      <CardHeader>
        <CardTitle>权限边界</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        {saveError ? <ErrorState inline message={saveError} /> : null}
        {canWrite ? null : (
          <p
            id="agent-mandate-readonly"
            className="text-xs text-muted-foreground"
          >
            只读：缺少 risk:mandate:write 权限。
          </p>
        )}
        <form
          noValidate
          onSubmit={handleSubmit}
          aria-describedby={canWrite ? undefined : "agent-mandate-readonly"}
          className="space-y-4"
        >
          <div className="grid gap-4 sm:grid-cols-2">
            <Field
              label="单票上限（%）"
              htmlFor="agent-mandate-position"
              required
              error={errors.positionPct}
            >
              <Input
                id="agent-mandate-position"
                type="number"
                inputMode="decimal"
                min={0}
                max={100}
                step={0.01}
                value={form.positionPct}
                disabled={!canWrite}
                onChange={(event) => updateField("positionPct", event.target.value)}
              />
            </Field>
            <Field
              label="总仓位上限（%）"
              htmlFor="agent-mandate-gross"
              required
              error={errors.grossPct}
            >
              <Input
                id="agent-mandate-gross"
                type="number"
                inputMode="decimal"
                min={0}
                max={100}
                step={0.01}
                value={form.grossPct}
                disabled={!canWrite}
                onChange={(event) => updateField("grossPct", event.target.value)}
              />
            </Field>
            <Field
              label="日亏损上限（%）"
              htmlFor="agent-mandate-daily-loss"
              required
              error={errors.dailyLossPct}
            >
              <Input
                id="agent-mandate-daily-loss"
                type="number"
                inputMode="decimal"
                min={0}
                max={100}
                step={0.01}
                value={form.dailyLossPct}
                disabled={!canWrite}
                onChange={(event) => updateField("dailyLossPct", event.target.value)}
              />
            </Field>
            <Field
              label="每日最多交易（笔）"
              htmlFor="agent-mandate-trades"
              required
              error={errors.trades}
            >
              <Input
                id="agent-mandate-trades"
                type="number"
                inputMode="numeric"
                min={0}
                step={1}
                value={form.trades}
                disabled={!canWrite}
                onChange={(event) => updateField("trades", event.target.value)}
              />
            </Field>
          </div>
          {canWrite ? (
            <div className="flex justify-end">
              <Button
                type="submit"
                size="sm"
                disabled={mutation.isPending || !dirty}
              >
                {mutation.isPending ? "保存中…" : "保存"}
              </Button>
            </div>
          ) : null}
        </form>
      </CardContent>
    </Card>
  );
}
