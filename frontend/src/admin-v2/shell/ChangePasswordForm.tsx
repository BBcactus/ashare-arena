import { useEffect, useState, type FormEvent } from "react";
import { useNavigate } from "react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ShieldAlert } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { adminErrorMessage } from "@/lib/admin-errors";
import { changeAdminPassword } from "@/lib/admin-api";
import { v2Path } from "../paths";
import { MIN_PASSWORD_LENGTH, validatePasswordChange } from "./change-password-model";

/**
 * 修改密码表单（T0.3 从 ChangePasswordDialog 抽出，供对话框与强制改密共用）。
 *
 * 成功后后端令所有会话失效：清空 query 缓存、回调使用方，再跳 `/admin-v2/login?changed=1`。
 * 本地校验走 `validatePasswordChange`（新密码至少 12 位、两次一致），服务端错误走 `adminErrorMessage`。
 */
export interface ChangePasswordFormProps {
  readonly onSuccess?: () => void;
  readonly onCancel?: () => void;
  /** 提交按钮文案（默认「修改密码」）。 */
  readonly submitLabel?: string;
  /** 提交中文案（默认「保存中…」）。 */
  readonly pendingLabel?: string;
  readonly onPendingChange?: (pending: boolean) => void;
}

export function ChangePasswordForm({
  onSuccess,
  onCancel,
  submitLabel = "修改密码",
  pendingLabel = "保存中…",
  onPendingChange,
}: ChangePasswordFormProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [attempted, setAttempted] = useState(false);
  const [serverError, setServerError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: () => changeAdminPassword(oldPassword, newPassword),
    onSuccess: () => {
      queryClient.clear();
      onSuccess?.();
      navigate(v2Path("login", {}, { changed: 1 }), { replace: true });
    },
    onError: (error) => {
      setServerError(adminErrorMessage(error));
    },
  });

  const isPending = mutation.isPending;

  useEffect(() => {
    onPendingChange?.(isPending);
  }, [isPending, onPendingChange]);

  const validationError = validatePasswordChange({
    oldPassword,
    newPassword,
    confirm,
  });
  const errorText = serverError ?? (attempted ? validationError : null);

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setAttempted(true);
    setServerError(null);
    if (validationError || isPending) return;
    mutation.mutate();
  };

  return (
    <form className="space-y-4" onSubmit={handleSubmit} noValidate>
      <div className="space-y-2">
        <Label htmlFor="admin-v2-old-password">当前密码</Label>
        <Input
          id="admin-v2-old-password"
          type="password"
          autoComplete="current-password"
          value={oldPassword}
          disabled={isPending}
          aria-invalid={errorText ? true : undefined}
          onChange={(event) => {
            setOldPassword(event.target.value);
            setServerError(null);
          }}
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="admin-v2-new-password">
          新密码（至少 {MIN_PASSWORD_LENGTH} 位）
        </Label>
        <Input
          id="admin-v2-new-password"
          type="password"
          autoComplete="new-password"
          value={newPassword}
          disabled={isPending}
          aria-invalid={errorText ? true : undefined}
          onChange={(event) => {
            setNewPassword(event.target.value);
            setServerError(null);
          }}
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="admin-v2-confirm-password">确认新密码</Label>
        <Input
          id="admin-v2-confirm-password"
          type="password"
          autoComplete="new-password"
          value={confirm}
          disabled={isPending}
          aria-invalid={errorText ? true : undefined}
          onChange={(event) => {
            setConfirm(event.target.value);
            setServerError(null);
          }}
        />
      </div>

      {errorText ? (
        <Alert variant="destructive">
          <ShieldAlert className="size-4" aria-hidden="true" />
          <AlertTitle>无法修改密码</AlertTitle>
          <AlertDescription>{errorText}</AlertDescription>
        </Alert>
      ) : null}

      <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
        {!isPending && onCancel ? (
          <Button type="button" variant="outline" onClick={onCancel}>
            取消
          </Button>
        ) : null}
        <Button type="submit" disabled={isPending}>
          {isPending ? pendingLabel : submitLabel}
        </Button>
      </div>
    </form>
  );
}
