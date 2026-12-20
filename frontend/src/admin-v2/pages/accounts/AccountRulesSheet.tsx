/**
 * 执行边界（账户规则）编辑抽屉（T2.1）：≥3 字段 → `FormSheet`。
 *
 * - 仓位/日亏上限按百分数输入、提交时换算为比例（`/100`），与旧页口径一致；
 * - 允许买入板块用 `aria-pressed` 开关按钮；打法 key 逗号/空白分隔、去空项；
 * - 校验失败就地字段提示；后端失败经 `adminErrorMessage` 留在抽屉顶部，不关抽屉；
 * - 已归档账户在描述里标注「已归档账户的规则不参与下单」。
 */
import * as React from "react";
import { Check } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  updateAdminAccountRules,
  type AdminAccount,
  type AdminAccountRulesInput,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { Field, FormFields, FormSheet } from "../../ui/form-sheet";
import {
  ARCHIVED_RULES_NOTE,
  BUY_BOARDS,
  boardsHint,
  rulesFormFromAccount,
  rulesFormIsDirty,
  rulesSuccessToast,
  validateRulesForm,
  type AccountRulesForm,
  type RulesValidation,
} from "./account-model";

export interface AccountRulesVariables {
  readonly accountId: string;
  readonly input: AdminAccountRulesInput;
}

export interface AccountRulesSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly account: AdminAccount | null;
}

type RulesField = NonNullable<RulesValidation["field"]>;

const EMPTY_RULES_FORM: AccountRulesForm = {
  maxPositionPct: "",
  maxGrossPct: "",
  maxDailyLossPct: "",
  maxTradesPerDay: "",
  allowedBoards: [],
  allowedPlaybooks: "",
  forbidden: "",
};

export function AccountRulesSheet({
  open,
  onOpenChange,
  account,
}: AccountRulesSheetProps) {
  const [form, setForm] = React.useState<AccountRulesForm>(() =>
    account ? rulesFormFromAccount(account) : EMPTY_RULES_FORM,
  );
  const [fieldError, setFieldError] = React.useState<{
    readonly field: RulesField;
    readonly error: string;
  } | null>(null);

  const mutation = useAdminMutation<AdminAccount, AccountRulesVariables>({
    mutationFn: (vars) => updateAdminAccountRules(vars.accountId, vars.input),
    invalidates: (vars) =>
      adminInvalidationKeys("accounts.updateRules", { accountId: vars.accountId }),
    successToast: (_vars, data) =>
      rulesSuccessToast(
        (data && typeof data.name === "string" && data.name) || account?.name || "",
      ),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  const wasOpenRef = React.useRef(false);
  const accountId = account?.account_id ?? null;
  React.useEffect(() => {
    if (open && account && !wasOpenRef.current) {
      setForm(rulesFormFromAccount(account));
      setFieldError(null);
      mutation.reset();
    }
    wasOpenRef.current = open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, accountId]);

  function patch(partial: Partial<AccountRulesForm>) {
    setForm((prev) => ({ ...prev, ...partial }));
    setFieldError(null);
  }

  function toggleBoard(board: string) {
    setForm((prev) => ({
      ...prev,
      allowedBoards: prev.allowedBoards.includes(board)
        ? prev.allowedBoards.filter((item) => item !== board)
        : [...prev.allowedBoards, board],
    }));
    setFieldError(null);
  }

  const handleSubmit = () => {
    if (!account || mutation.isPending) return;
    const check = validateRulesForm(form);
    if (!check.ok || !check.value) {
      setFieldError({
        field: check.field ?? "maxPositionPct",
        error: check.error ?? "请检查填写内容",
      });
      return;
    }
    setFieldError(null);
    mutation.reset();
    mutation.mutate({ accountId: account.account_id, input: check.value });
  };

  const errorOf = (field: RulesField) =>
    fieldError?.field === field ? fieldError.error : null;

  return (
    <FormSheet
      open={open && account !== null}
      onOpenChange={onOpenChange}
      title={`执行边界 · ${account?.name ?? ""}`}
      description={account?.archived ? ARCHIVED_RULES_NOTE : undefined}
      submitLabel="保存"
      pendingLabel="保存中…"
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      dirty={account ? rulesFormIsDirty(account, form) : false}
      onSubmit={handleSubmit}
    >
      <FormFields>
        <Field
          label="单票上限（%）"
          htmlFor="rules-max-position"
          required
          error={errorOf("maxPositionPct")}
        >
          <Input
            id="rules-max-position"
            type="number"
            inputMode="decimal"
            min={0.01}
            max={100}
            step={0.01}
            value={form.maxPositionPct}
            onChange={(event) => patch({ maxPositionPct: event.target.value })}
          />
        </Field>
        <Field
          label="总仓上限（%）"
          htmlFor="rules-max-gross"
          required
          error={errorOf("maxGrossPct")}
        >
          <Input
            id="rules-max-gross"
            type="number"
            inputMode="decimal"
            min={0.01}
            max={100}
            step={0.01}
            value={form.maxGrossPct}
            onChange={(event) => patch({ maxGrossPct: event.target.value })}
          />
        </Field>
        <Field
          label="日亏熔断（%）"
          htmlFor="rules-max-daily-loss"
          required
          error={errorOf("maxDailyLossPct")}
        >
          <Input
            id="rules-max-daily-loss"
            type="number"
            inputMode="decimal"
            min={0.01}
            max={100}
            step={0.01}
            value={form.maxDailyLossPct}
            onChange={(event) => patch({ maxDailyLossPct: event.target.value })}
          />
        </Field>
        <Field
          label="每日最多笔数"
          htmlFor="rules-max-trades"
          required
          error={errorOf("maxTradesPerDay")}
        >
          <Input
            id="rules-max-trades"
            type="number"
            inputMode="numeric"
            min={0}
            max={1000}
            step={1}
            value={form.maxTradesPerDay}
            onChange={(event) => patch({ maxTradesPerDay: event.target.value })}
          />
        </Field>
        <Field label="允许买入板块" hint={boardsHint(form.allowedBoards)}>
          <div
            role="group"
            aria-label="允许买入板块"
            className="flex flex-wrap gap-1.5"
          >
            {BUY_BOARDS.map(([key, label]) => {
              const active = form.allowedBoards.includes(key);
              return (
                <Button
                  key={key}
                  type="button"
                  size="sm"
                  variant={active ? "default" : "outline"}
                  aria-pressed={active}
                  data-slot="rules-board"
                  onClick={() => toggleBoard(key)}
                >
                  {active ? <Check className="size-3.5" aria-hidden="true" /> : null}
                  {label}
                </Button>
              );
            })}
          </div>
        </Field>
        <Field label="允许打法" htmlFor="rules-allowed-playbooks">
          <Input
            id="rules-allowed-playbooks"
            value={form.allowedPlaybooks}
            placeholder="打法 key，逗号分隔；留空不限"
            onChange={(event) => patch({ allowedPlaybooks: event.target.value })}
          />
        </Field>
        <Field label="禁买打法" htmlFor="rules-forbidden">
          <Input
            id="rules-forbidden"
            value={form.forbidden}
            placeholder="打法 key，逗号分隔"
            onChange={(event) => patch({ forbidden: event.target.value })}
          />
        </Field>
      </FormFields>
    </FormSheet>
  );
}
