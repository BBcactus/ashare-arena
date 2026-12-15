import { PageHeader } from "@/components/layout/page-header";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { LineChart, LogIn, ShieldAlert, UserPlus } from "lucide-react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useAuthStore } from "@/lib/auth-storage";
import { loginUser, registerUser } from "@/lib/user-auth";

interface LocationState {
  from?: string;
}

export function LoginPage() {
  const token = useAuthStore((state) => state.token);
  const setToken = useAuthStore((state) => state.setToken);
  const navigate = useNavigate();
  const location = useLocation();
  const qc = useQueryClient();
  const from = (location.state as LocationState | null)?.from ?? "/chat";

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [confirm, setConfirm] = useState("");

  const login = useMutation({
    mutationFn: () => loginUser(username, password),
    onSuccess: (data) => {
      setToken(data.access_token);
      qc.clear();
      navigate(from, { replace: true });
    },
  });

  const register = useMutation({
    mutationFn: () => registerUser(username, password, displayName, inviteCode),
    onSuccess: () => {
      // 注册成功直接登录，省一次输入
      login.mutate();
    },
  });

  if (token) return <Navigate to={from} replace />;

  const registerError =
    password.length > 0 && password.length < 8
      ? "口令至少 8 位"
      : confirm.length > 0 && password !== confirm
        ? "两次输入的口令不一致"
        : null;

  const error = login.error ?? register.error;

  return (
    <div className="space-y-4 flex min-h-screen items-center justify-center bg-muted/30 p-4">
      <Card className="w-full max-w-md">
        <CardHeader>
          <div className="flex items-center gap-2">
            <span className="grid size-9 place-items-center rounded-md bg-foreground text-background">
              <LineChart className="size-5" />
            </span>
            <PageHeader title="登录 / 注册" />
          </div>
        </CardHeader>
        <CardContent>
          <Tabs defaultValue="login">
            <TabsList className="grid w-full grid-cols-2">
              <TabsTrigger value="login">登录</TabsTrigger>
              <TabsTrigger value="register">注册</TabsTrigger>
            </TabsList>

            <TabsContent value="login">
              <form
                className="space-y-4 pt-4"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (!username || !password) return;
                  login.mutate();
                }}
              >
                <div className="space-y-2">
                  <Label htmlFor="login-username">用户名</Label>
                  <Input
                    id="login-username"
                    autoComplete="username"
                    value={username}
                    onChange={(event) => setUsername(event.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="login-password">口令</Label>
                  <Input
                    id="login-password"
                    type="password"
                    autoComplete="current-password"
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                  />
                </div>
                <Button
                  type="submit"
                  className="w-full"
                  disabled={login.isPending || !username || !password}
                >
                  <LogIn className="mr-2 size-4" />
                  {login.isPending ? "登录中…" : "登录"}
                </Button>
              </form>
            </TabsContent>

            <TabsContent value="register">
              <form
                className="space-y-4 pt-4"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (registerError || !username || !password) return;
                  register.mutate();
                }}
              >
                <div className="space-y-2">
                  <Label htmlFor="reg-username">用户名（3-32 位字母数字 _ . -）</Label>
                  <Input
                    id="reg-username"
                    autoComplete="username"
                    value={username}
                    onChange={(event) => setUsername(event.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="reg-name">昵称（可空）</Label>
                  <Input
                    id="reg-name"
                    value={displayName}
                    onChange={(event) => setDisplayName(event.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="reg-invite">邀请码（如需）</Label>
                  <Input
                    id="reg-invite"
                    autoComplete="off"
                    value={inviteCode}
                    onChange={(event) => setInviteCode(event.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="reg-password">口令（至少 8 位）</Label>
                  <Input
                    id="reg-password"
                    type="password"
                    autoComplete="new-password"
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="reg-confirm">确认口令</Label>
                  <Input
                    id="reg-confirm"
                    type="password"
                    autoComplete="new-password"
                    value={confirm}
                    onChange={(event) => setConfirm(event.target.value)}
                  />
                </div>
                <Button
                  type="submit"
                  className="w-full"
                  disabled={
                    register.isPending ||
                    login.isPending ||
                    Boolean(registerError) ||
                    !username ||
                    !password
                  }
                >
                  <UserPlus className="mr-2 size-4" />
                  {register.isPending ? "注册中…" : "注册并登录"}
                </Button>
              </form>
            </TabsContent>
          </Tabs>

          {(error || registerError) && (
            <Alert variant="destructive" className="mt-4">
              <ShieldAlert className="size-4" />
              <AlertTitle>没能进去</AlertTitle>
              <AlertDescription>
                {registerError || (error as Error).message}
              </AlertDescription>
            </Alert>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
