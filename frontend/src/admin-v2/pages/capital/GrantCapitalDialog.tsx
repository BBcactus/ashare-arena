/**
 * 发放本金弹窗（T2.2，parity #3）：`FormDialog` + `Field`，金额/备注两字段。
 *
 * 纯展示组件：表单值与字段错误由页面持有，便于 SSR 直接渲染校验/提交中/错误态。
 * 校验时机为失焦 + 提交；提交失败保留输入；服务端错误经 `adminErrorMessage` 由页面传入。
 */
import type { AdminCapitalRow } from "@/lib/admin-api";
import { Input } from "@/components/ui/input";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import { KeyValueList } from "../../ui/key-value-list";
import {
  capitalOwnerFullName,
  DEFAULT_GRANT_NOTE,
  formatCapitalAmount,
  GRANT_NOTE_MAX_LENGTH,
  grantFormIsDirty,
  type GrantField,
  type GrantFieldErrors,
  type GrantFormValues,
} from "./capital-model";

export interface GrantCapitalDialogProps {
  readonly target: AdminCapitalRow | null;
  readonly values: GrantFormValues;
  readonly errors: GrantFieldErrors;
  /** 服务端/汇总错误；由页面经 `adminErrorMessage` 转译。 */
  readonly error?: string | null;
  readonly isPending?: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly onChange: (field: GrantField, value: string) => void;
  readonly onBlur: (field: GrantField) => void;
  readonly onSubmit: () => void;
}

export function GrantCapitalDialog({
  target,
  values,
  errors,
  error = null,
  isPending = false,
  onOpenChange,
  onChange,
  onBlur,
  onSubmit,
}: GrantCapitalDialogProps) {
  return (
    <FormDialog
      open={target !== null}
      onOpenChange={onOpenChange}
      title="发放本金"
      submitLabel="发放"
      cancelLabel="取消"
      pendingLabel="发放中…"
      isPending={isPending}
      error={error}
      dirty={grantFormIsDirty(values)}
      onSubmit={onSubmit}
    >
      <div className="space-y-4">
        {target ? (
          <KeyValueList
            items={[
              { label: "收款本金池", value: capitalOwnerFullName(target) },
              {
                label: "当前可用",
                value: (
                  <span className="whitespace-nowrap tabular-nums">
                    {formatCapitalAmount(target.available_capital)}
                  </span>
                ),
              },
            ]}
          />
        ) : null}
        <Field
          label="金额（元）"
          htmlFor="grant-amount"
          required
          error={errors.amount}
        >
          <Input
            id="grant-amount"
            type="number"
            inputMode="decimal"
            min={0.01}
            step="0.01"
            value={values.amount}
            placeholder="100000"
            autoComplete="off"
            aria-required="true"
            disabled={isPending}
            onChange={(event) => onChange("amount", event.target.value)}
            onBlur={() => onBlur("amount")}
          />
        </Field>
        <Field
          label="备注"
          htmlFor="grant-note"
          required
          error={errors.note}
        >
          <Input
            id="grant-note"
            value={values.note}
            placeholder={DEFAULT_GRANT_NOTE}
            maxLength={GRANT_NOTE_MAX_LENGTH}
            autoComplete="off"
            aria-required="true"
            disabled={isPending}
            onChange={(event) => onChange("note", event.target.value)}
            onBlur={() => onBlur("note")}
          />
        </Field>
      </div>
    </FormDialog>
  );
}

export default GrantCapitalDialog;
