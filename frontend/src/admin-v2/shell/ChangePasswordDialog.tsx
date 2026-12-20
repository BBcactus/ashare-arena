import { useEffect, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ChangePasswordForm } from "./ChangePasswordForm";

export interface ChangePasswordDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
}

/**
 * 修改密码对话框（T0.2；T0.3 表单抽到 `ChangePasswordForm` 与强制改密共用）。
 *
 * 改密成功后后端会让所有会话失效：清空 query 缓存并回 `/admin-v2/login?changed=1`。
 * 提交中禁止关闭/取消（按钮显示「保存中…」），避免用户误以为已中止请求。
 */
export function ChangePasswordDialog({ open, onOpenChange }: ChangePasswordDialogProps) {
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) setBusy(false);
  }, [open]);

  const handleOpenChange = (next: boolean) => {
    if (!next && busy) return;
    onOpenChange(next);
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
        <ChangePasswordForm
          submitLabel="修改密码"
          onCancel={() => handleOpenChange(false)}
          onSuccess={() => onOpenChange(false)}
          onPendingChange={setBusy}
        />
      </DialogContent>
    </Dialog>
  );
}
