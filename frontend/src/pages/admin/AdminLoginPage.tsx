import { PageHeader } from "@/components/layout/page-header";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { KeyRound, ShieldAlert, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { loginAdmin } from "@/lib/admin-api";

interface LoginLocationState {
  from?: string;
  changed?: boolean;
}

export function AdminLoginPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const state = (location.state || {}) as LoginLocationState;
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");

  const mutation = useMutation({
    mutationFn: () => loginAdmin(username.trim(), password),
    onSuccess: (data) => {
      queryClient.setQueryData(["admin", "me"], data);
      navigate(state.from && state.from.startsWith("/admin") ? state.from : "/admin", {
        replace: true,
      });
    },
  });

  return (
    <div className="space-y-4 flex min-h-screen items-center justify-center bg-muted/30 p-4">
      <Card className="w-full max-w-sm">
        <CardHeader variant="description">
          <div className="mb-2 flex items-center gap-2">
            <ShieldCheck className="h-5 w-5" />
            <span className="text-sm font-medium text-muted-foreground">
              缅A竞技台
            </span>
          </div>
          <PageHeader title="管理后台" />
          <CardDescription>仅限管理员 · 操作留痕</CardDescription>
        </CardHeader>
        <CardContent>
          {state.changed && (
            <Alert className="mb-4">
              <ShieldCheck className="h-4 w-4" />
              <AlertTitle>密码已修改</AlertTitle>
              <AlertDescription>原会话已全部失效，请用新密码重新登录。</AlertDescription>
            </Alert>
          )}

          <form
            className="space-y-4"
            onSubmit={(event) => {
              event.preventDefault();
              if (!username.trim() || !password) return;
              mutation.mutate();
            }}
          >
            <div className="space-y-2">
              <Label htmlFor="admin-username">用户名</Label>
              <Input
                id="admin-username"
                autoComplete="username"
                autoFocus
                value={username}
                onChange={(event) => setUsername(event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="admin-password">密码</Label>
              <Input
                id="admin-password"
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>

            {mutation.error && (
              <Alert variant="destructive">
                <ShieldAlert className="h-4 w-4" />
                <AlertTitle>登录失败</AlertTitle>
                <AlertDescription>{(mutation.error as Error).message}</AlertDescription>
              </Alert>
            )}

            <Button
              type="submit"
              className="w-full"
              disabled={mutation.isPending || !username.trim() || !password}
            >
              <KeyRound className="mr-1 h-4 w-4" />
              {mutation.isPending ? "登录中…" : "登录"}
            </Button>
          </form>

          <p className="mt-4 text-center text-xs text-muted-foreground">
            <Link to="/chat" className="underline underline-offset-4">
              返回交易台
            </Link>
          </p>
        </CardContent>
      </Card>
    </div>
  );
}
