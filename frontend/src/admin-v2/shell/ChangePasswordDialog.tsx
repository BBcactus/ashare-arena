import { useEffect, useState, type FormEvent } from "react";
import { useNavigate } from "react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ShieldAlert } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { adminErrorMessage } from "@/lib/admin-errors";
import { changeAdminPassword } from "@/lib/admin-api";
import { v2Path } from "../paths";

const MIN_PASSWORD_LENGTH = 12;

export interface ChangePasswordDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
}

/**
 * 修改密码对话框（T0.2，用户菜单入口）。
 *
 * 改密成功后后端会让所有会话失效：清空 query 缓存并回 `/admin-v2/login`（带 `?changed=1` 供 T0.3 登录页提示）。
 * 提交中禁止关闭/取消（按钮显示「保存中…」），避免用户误以为已中止请求。
 */
export function ChangePasswordDialog({ open, onOpenChange }: ChangePasswordDialogProps) {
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
      onOpenChange(false);
      navigate(v2Path("login", {}, { changed: 1 }), { replace: true });
    },
    onError: (error) => {
      setServerError(adminErrorMessage(error));
    },
  });

  useEffect(() => {
    if (!open) return;
    setOldPassword("");
    setNewPassword("");
    setConfirm("");
    setAttempted(false);
    setServerError(null);
    mutation.reset();
    // 每次打开重置表单；mutation 对象每次渲染换引用，不能进依赖
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const validationError = !oldPassword
    ? "请输入当前密码"
    : newPassword.length < MIN_PASSWORD_LENGTH
      ? `新密码至少 ${MIN_PASSWORD_LENGTH} 位`
      : newPassword !== confirm
        ? "两次输入的新密码不一致"
        : null;
  const errorText = serverError ?? (attempted ? validationError : null);
  const isPending = mutation.isPending;

  const handleOpenChange = (next: boolean) => {
    if (!next && isPending) return;
    if (!next) {
      setAttempted(false);
      setServerError(null);
    }
    onOpenChange(next);
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setAttempted(true);
    setServerError(null);
    if (validationError || isPending) return;
    mutation.mutate();
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>修改密码</DialogTitle>
          <DialogDescription>
            修改后所有已登录会话失效，需要用新密码重新登录。
          </DialogDescription>
        </DialogHeader>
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

          <DialogFooter>
            {!isPending ? (
              <Button
                type="button"
                variant="outline"
                onClick={() => handleOpenChange(false)}
              >
                取消
              </Button>
            ) : null}
            <Button type="submit" disabled={isPending}>
              {isPending ? "保存中…" : "修改密码"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
