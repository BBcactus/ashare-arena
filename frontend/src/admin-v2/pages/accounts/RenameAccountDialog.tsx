/**
 * 改名弹窗（T2.1）：`FormDialog` + 提交中禁用 + 失败保留弹窗与已输入内容。
 *
 * 旧页保存即关窗，失败后内容丢失（plan §3 parity #2 要修）；这里只有后端成功后才关，
 * 错误经 `adminErrorMessage` 显示在弹窗顶部，提交期间按钮显示「保存中…」并禁用。
 */
import * as React from "react";

import { Input } from "@/components/ui/input";
import { renameAdminAccount, type AdminAccount } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import {
  ACCOUNT_NAME_MAX_LENGTH,
  renameSuccessToast,
  validateRename,
} from "./account-model";

export interface RenameAccountVariables {
  readonly accountId: string;
  readonly name: string;
}

export interface RenameAccountDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly account: AdminAccount | null;
}

export function RenameAccountDialog({
  open,
  onOpenChange,
  account,
}: RenameAccountDialogProps) {
  const [value, setValue] = React.useState(account?.name ?? "");
  const [fieldError, setFieldError] = React.useState<string | null>(null);

  const mutation = useAdminMutation<AdminAccount, RenameAccountVariables>({
    mutationFn: (vars) => renameAdminAccount(vars.accountId, vars.name),
    invalidates: (vars) =>
      adminInvalidationKeys("accounts.rename", { accountId: vars.accountId }),
    successToast: (vars, data) =>
      renameSuccessToast(
        (data && typeof data.name === "string" && data.name) || vars.name,
      ),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  const wasOpenRef = React.useRef(false);
  const accountId = account?.account_id ?? null;
  const accountName = account?.name ?? "";
  React.useEffect(() => {
    if (open && !wasOpenRef.current) {
      setValue(accountName);
      setFieldError(null);
      mutation.reset();
    }
    wasOpenRef.current = open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, accountId]);

  const dirty = account !== null && value !== account.name;

  const handleSubmit = () => {
    if (!account || mutation.isPending) return;
    const check = validateRename(value);
    if (!check.ok || check.value === undefined) {
      setFieldError(check.error ?? "账户名不合法");
      return;
    }
    setFieldError(null);
    mutation.reset();
    mutation.mutate({ accountId: account.account_id, name: check.value });
  };

  return (
    <FormDialog
      open={open && account !== null}
      onOpenChange={onOpenChange}
      title="改名"
      submitLabel="保存"
      pendingLabel="保存中…"
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <Field
        label="账户名"
        htmlFor="rename-account-name"
        required
        error={fieldError}
      >
        <Input
          id="rename-account-name"
          value={value}
          maxLength={ACCOUNT_NAME_MAX_LENGTH}
          autoComplete="off"
          onChange={(event) => {
            setValue(event.target.value);
            setFieldError(null);
          }}
        />
      </Field>
    </FormDialog>
  );
}
