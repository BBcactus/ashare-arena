/**
 * 新建账户弹窗（T2.1）：`FormDialog` + 可搜索归属人 + 初始本金校验。
 *
 * - 归属人用 `OptionPicker` 搜索（名称 / principal_id / kind）；
 * - 账户名留空由后端自动编号，填了则 ≤32 字；
 * - 初始本金 ≥1 元，校验失败在字段下就地提示（`Field error`），不提交；
 * - 后端错误统一经 `adminErrorMessage` 展示在弹窗顶部，弹窗保留已填内容。
 */
import * as React from "react";

import { Input } from "@/components/ui/input";
import {
  createAdminAccount,
  type AdminAccount,
  type AdminPrincipalOption,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import {
  ACCOUNT_NAME_MAX_LENGTH,
  DEFAULT_INITIAL_CAPITAL,
  createSuccessToast,
  filterPrincipals,
  principalOptionLabel,
  validateNewAccount,
  type NewAccountValidation,
} from "./account-model";
import { OptionPicker, type OptionPickerItem } from "./OptionPicker";

export interface CreateAccountVariables {
  readonly principal_id: string;
  readonly name?: string;
  readonly initial_capital: number;
}

export interface CreateAccountDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly principals: readonly AdminPrincipalOption[];
  readonly principalsLoading?: boolean;
  readonly principalsError?: string | null;
}

type FieldKey = NonNullable<NewAccountValidation["field"]>;

export function CreateAccountDialog({
  open,
  onOpenChange,
  principals,
  principalsLoading = false,
  principalsError = null,
}: CreateAccountDialogProps) {
  const [principalId, setPrincipalId] = React.useState<string | null>(null);
  const [name, setName] = React.useState("");
  const [capital, setCapital] = React.useState(DEFAULT_INITIAL_CAPITAL);
  const [principalKeyword, setPrincipalKeyword] = React.useState("");
  const [fieldError, setFieldError] = React.useState<{
    readonly field: FieldKey;
    readonly error: string;
  } | null>(null);

  const mutation = useAdminMutation<AdminAccount, CreateAccountVariables>({
    mutationFn: (input) => createAdminAccount(input),
    invalidates: () => adminInvalidationKeys("accounts.create"),
    successToast: (vars, data) =>
      createSuccessToast(
        (data && typeof data.name === "string" && data.name) || vars.name || "",
      ),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  const wasOpenRef = React.useRef(false);
  React.useEffect(() => {
    if (open && !wasOpenRef.current) {
      setPrincipalId(null);
      setName("");
      setCapital(DEFAULT_INITIAL_CAPITAL);
      setPrincipalKeyword("");
      setFieldError(null);
      mutation.reset();
    }
    wasOpenRef.current = open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const items: OptionPickerItem[] = filterPrincipals(principals, principalKeyword).map(
    (principal) => ({
      id: principal.principal_id,
      label: principalOptionLabel(principal),
      meta: `#${principal.principal_id} · ${principal.kind}`,
    }),
  );
  const emptyText = principalKeyword.trim()
    ? `没有匹配「${principalKeyword.trim()}」的归属人`
    : (principalsError ?? "没有可归属的用户");

  const dirty =
    principalId !== null || name !== "" || capital !== DEFAULT_INITIAL_CAPITAL;

  const handleSubmit = () => {
    if (mutation.isPending) return;
    const check = validateNewAccount({ principalId, name, capital });
    if (!check.ok || !check.value) {
      setFieldError({
        field: check.field ?? "principal",
        error: check.error ?? "请检查填写内容",
      });
      return;
    }
    setFieldError(null);
    mutation.reset();
    mutation.mutate(check.value);
  };

  return (
    <FormDialog
      open={open}
      onOpenChange={onOpenChange}
      title="新建账户"
      description="指定归属人，账户由管理员统一开通。"
      submitLabel="创建"
      pendingLabel="创建中…"
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <OptionPicker
        id="create-account-principal"
        label="归属人"
        required
        error={fieldError?.field === "principal" ? fieldError.error : null}
        searchValue={principalKeyword}
        onSearchChange={setPrincipalKeyword}
        searchPlaceholder="搜索归属人"
        searchLabel="搜索归属人"
        items={items}
        selectedId={principalId}
        onSelect={(id) => {
          setPrincipalId(id);
          setFieldError(null);
        }}
        emptyText={emptyText}
        isLoading={principalsLoading}
      />
      <Field
        label="账户名"
        htmlFor="create-account-name"
        error={fieldError?.field === "name" ? fieldError.error : null}
      >
        <Input
          id="create-account-name"
          value={name}
          placeholder="留空自动编号"
          maxLength={ACCOUNT_NAME_MAX_LENGTH}
          onChange={(event) => {
            setName(event.target.value);
            setFieldError(null);
          }}
        />
      </Field>
      <Field
        label="初始本金（元）"
        htmlFor="create-account-capital"
        error={fieldError?.field === "capital" ? fieldError.error : null}
      >
        <Input
          id="create-account-capital"
          type="number"
          min={1}
          step={1}
          inputMode="decimal"
          value={capital}
          onChange={(event) => {
            setCapital(event.target.value);
            setFieldError(null);
          }}
        />
      </Field>
    </FormDialog>
  );
}
