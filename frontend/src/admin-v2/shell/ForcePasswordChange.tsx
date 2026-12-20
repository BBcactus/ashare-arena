import { ShieldAlert } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader } from "@/components/ui/card";
import type { AdminPrincipal } from "@/lib/admin-api";
import { ChangePasswordForm } from "./ChangePasswordForm";

/**
 * 强制改密页（T0.3）：`principal.admin.must_change_password === true` 时由 `RequireAdminV2`
 * 整屏渲染，不进入 `AdminShell`（侧栏/业务页都不可见）。
 *
 * 表单复用 `ChangePasswordForm`；成功后清空缓存并回登录页带 `?changed=1`。
 */
export interface ForcePasswordChangeProps {
  readonly principal?: AdminPrincipal | null;
}

export function ForcePasswordChange({ principal }: ForcePasswordChangeProps) {
  const account = principal?.admin;
  const displayName =
    account?.display_name || account?.username || "当前管理员";

  return (
    <div className="admin-v2-root flex min-h-screen items-center justify-center bg-background px-4 py-6 text-foreground">
      <Card className="w-full max-w-[400px]">
        <CardHeader variant="description">
          <div className="mb-2 flex size-12 items-center justify-center rounded-full bg-muted text-muted-foreground">
            <ShieldAlert className="size-6" aria-hidden="true" />
          </div>
          <h1 className="text-xl font-semibold tracking-tight">首次登录需修改密码</h1>
          <CardDescription>
            {displayName} · 改密后所有会话失效，需要用新密码重新登录。
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ChangePasswordForm submitLabel="修改密码并重新登录" />
        </CardContent>
      </Card>
    </div>
  );
}

export default ForcePasswordChange;
