import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ShieldAlert } from "lucide-react";
import { useState } from "react";
import { Navigate, Outlet, useLocation, useNavigate } from "react-router-dom";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  AdminApiError,
  adminMeQueryOptions,
  changeAdminPassword,
  type AdminPrincipal,
} from "@/lib/admin-api";

function LoadingState() {
  return (
    <div className="flex min-h-screen items-center justify-center p-4">
      <div className="w-full max-w-md space-y-3">
        <Skeleton className="h-8 w-40" />
        <Skeleton className="h-32 w-full" />
        <Skeleton className="h-32 w-full" />
      </div>
    </div>
  );
}

/** 首登/改密后强制改密：不改不放行。 */
function ForcePasswordChange({ principal }: { principal: AdminPrincipal }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirm, setConfirm] = useState("");

  const mutation = useMutation({
    mutationFn: () => changeAdminPassword(oldPassword, newPassword),
    onSuccess: () => {
      queryClient.clear();
      navigate("/admin/login", { replace: true, state: { changed: true } });
    },
  });

  const localError =
    newPassword.length > 0 && newPassword.length < 12
      ? "新密码至少 12 位"
      : confirm.length > 0 && newPassword !== confirm
        ? "两次输入的新密码不一致"
        : null;

  return (
    <div className="flex min-h-screen items-center justify-center bg-muted/30 p-4">
      <Card className="w-full max-w-md">
        <CardHeader variant="description">
          <CardTitle>首次登录需修改密码</CardTitle>
          <CardDescription>
            {principal.admin.display_name || principal.admin.username} · 改密后会话全部失效
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form
            className="space-y-4"
            onSubmit={(event) => {
              event.preventDefault();
              if (localError || !oldPassword || !newPassword) return;
              mutation.mutate();
            }}
          >
            <div className="space-y-2">
              <Label htmlFor="old-password">当前密码</Label>
              <Input
                id="old-password"
                type="password"
                autoComplete="current-password"
                value={oldPassword}
                onChange={(event) => setOldPassword(event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="new-password">新密码（至少 12 位）</Label>
              <Input
                id="new-password"
                type="password"
                autoComplete="new-password"
                value={newPassword}
                onChange={(event) => setNewPassword(event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="confirm-password">确认新密码</Label>
              <Input
                id="confirm-password"
                type="password"
                autoComplete="new-password"
                value={confirm}
                onChange={(event) => setConfirm(event.target.value)}
              />
            </div>

            {(localError || mutation.error) && (
              <Alert variant="destructive">
                <ShieldAlert className="h-4 w-4" />
                <AlertTitle>无法修改密码</AlertTitle>
                <AlertDescription>
                  {localError || (mutation.error as Error).message}
                </AlertDescription>
              </Alert>
            )}

            <Button
              type="submit"
              className="w-full"
              disabled={
                mutation.isPending || Boolean(localError) || !oldPassword || !newPassword
              }
            >
              {mutation.isPending ? "提交中…" : "修改密码并重新登录"}
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}

export function RequireAdmin() {
  const location = useLocation();
  const queryClient = useQueryClient();
  const query = useQuery(adminMeQueryOptions);

  if (query.isLoading) return <LoadingState />;

  if (query.isError) {
    const status =
      query.error instanceof AdminApiError ? query.error.status : 0;
    if (status === 401 || status === 403) {
      return (
        <Navigate
          to="/admin/login"
          replace
          state={{ from: location.pathname }}
        />
      );
    }
    return (
      <div className="flex min-h-screen items-center justify-center p-4">
        <Card className="w-full max-w-md">
          <CardHeader variant="description">
            <CardTitle>后台连接失败</CardTitle>
            <CardDescription>无法确认登录状态，请检查后端服务。</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <Alert variant="destructive">
              <ShieldAlert className="h-4 w-4" />
              <AlertTitle>请求失败</AlertTitle>
              <AlertDescription>{(query.error as Error).message}</AlertDescription>
            </Alert>
            <div className="flex gap-2">
              <Button onClick={() => query.refetch()}>重试</Button>
              <Button
                variant="outline"
                onClick={() => {
                  queryClient.clear();
                  window.location.assign("/admin/login");
                }}
              >
                重新登录
              </Button>
            </div>
          </CardContent>
        </Card>
      </div>
    );
  }

  if (!query.data) return <LoadingState />;
  if (query.data.admin.must_change_password) {
    return <ForcePasswordChange principal={query.data} />;
  }
  return <Outlet />;
}
