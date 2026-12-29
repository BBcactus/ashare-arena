import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useLocation } from "react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Eye, EyeOff, ShieldAlert, ShieldCheck } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminMeQueryOptions } from "@/lib/admin-api";
import { useAdminBase } from "../../shell/admin-base";
import {
  DEFAULT_LOGIN_RETRY_AFTER_SECONDS,
  isRateLimitedLoginError,
  loginAdminV2,
  loginRetryAfterSecondsOf,
} from "../../api/login";
import {
  loginPasswordChanged,
  rateLimitCountdownSeconds,
  rateLimitMessage,
  resolveLoginTarget,
} from "./login-model";

/**
 * admin-v2 管理员登录页（T0.3）：壳外独立整屏卡（max-w-[400px]）。
 *
 * - 错误文案统一走 `adminErrorMessage`；429 显示「尝试次数过多，请在 N 秒后重试」，
 *   按 `Retry-After` 倒计时并禁用提交，归零后恢复可提交；
 * - `?next=` 只接受站内合法路径（`resolveLoginTarget`），非法值回运行总览；
 * - 改密成功回来带 `?changed=1` 时显示「密码已修改」提示；
 * - 登录成功把返回的 principal 写入 `adminMeQueryOptions` 缓存后跳登录前路径。
 */
export function LoginPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const adminBase = useAdminBase();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [retryEndsAt, setRetryEndsAt] = useState<number | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const changed = loginPasswordChanged(location.search);
  const remainingSeconds = rateLimitCountdownSeconds(retryEndsAt, nowMs);
  const rateLimited = retryEndsAt !== null && remainingSeconds > 0;
  const displayError =
    rateLimited ? rateLimitMessage(remainingSeconds) : errorText;

  useEffect(() => {
    if (retryEndsAt === null) return;
    const timer = window.setInterval(() => {
      const now = Date.now();
      setNowMs(now);
      if (now >= retryEndsAt) {
        window.clearInterval(timer);
        setRetryEndsAt(null);
        setErrorText(null);
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [retryEndsAt]);

  const mutation = useMutation({
    mutationFn: () => loginAdminV2(username, password),
    onSuccess: (result) => {
      queryClient.setQueryData(adminMeQueryOptions.queryKey, result);
      navigate(resolveLoginTarget(location.search, adminBase), { replace: true });
    },
    onError: (error) => {
      if (isRateLimitedLoginError(error)) {
        const seconds =
          loginRetryAfterSecondsOf(error) ?? DEFAULT_LOGIN_RETRY_AFTER_SECONDS;
        const now = Date.now();
        setNowMs(now);
        setRetryEndsAt(now + seconds * 1000);
        setErrorText(rateLimitMessage(0));
        return;
      }
      setRetryEndsAt(null);
      setErrorText(adminErrorMessage(error));
    },
  });

  const isPending = mutation.isPending;
  const submitDisabled =
    isPending || rateLimited || !username.trim() || password.length === 0;

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitDisabled) return;
    setErrorText(null);
    mutation.mutate();
  };

  return (
    <div className="admin-v2-root flex min-h-screen items-center justify-center bg-background px-4 py-6 text-foreground">
      <Card className="w-full max-w-[400px] p-6">
        <div className="mb-6 space-y-1 text-center">
          <div className="mx-auto mb-3 flex size-12 items-center justify-center rounded-full bg-muted text-muted-foreground">
            <ShieldCheck className="size-6" aria-hidden="true" />
          </div>
          <h1 className="text-xl font-semibold tracking-tight">管理后台</h1>
          <p className="text-sm text-muted-foreground">请使用管理员账号登录</p>
        </div>

        {changed ? (
          <Alert className="mb-4">
            <AlertTitle>密码已修改</AlertTitle>
            <AlertDescription>
              原会话已全部失效，请用新密码重新登录。
            </AlertDescription>
          </Alert>
        ) : null}

        {displayError ? (
          <Alert variant="destructive" className="mb-4">
            <ShieldAlert className="size-4" aria-hidden="true" />
            <AlertTitle>登录失败</AlertTitle>
            <AlertDescription>{displayError}</AlertDescription>
          </Alert>
        ) : null}

        <form className="space-y-4" onSubmit={handleSubmit} noValidate>
          <div className="space-y-2">
            <Label htmlFor="admin-v2-login-username">管理员账号</Label>
            <Input
              id="admin-v2-login-username"
              name="username"
              autoComplete="username"
              value={username}
              disabled={isPending}
              onChange={(event) => {
                setUsername(event.target.value);
                if (retryEndsAt === null) setErrorText(null);
              }}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="admin-v2-login-password">密码</Label>
            <div className="relative">
              <Input
                id="admin-v2-login-password"
                name="password"
                type={showPassword ? "text" : "password"}
                autoComplete="current-password"
                value={password}
                disabled={isPending}
                className="pr-20"
                onChange={(event) => {
                  setPassword(event.target.value);
                  if (retryEndsAt === null) setErrorText(null);
                }}
              />
              <Button
                type="button"
                variant="ghost"
                size="sm"
                aria-label={showPassword ? "隐藏密码" : "显示密码"}
                aria-pressed={showPassword}
                className="absolute right-1 top-1/2 h-7 -translate-y-1/2 px-2 text-xs text-muted-foreground hover:text-foreground"
                onClick={() => setShowPassword((value) => !value)}
              >
                {showPassword ? (
                  <EyeOff className="size-4" aria-hidden="true" />
                ) : (
                  <Eye className="size-4" aria-hidden="true" />
                )}
                <span>{showPassword ? "隐藏" : "显示"}</span>
              </Button>
            </div>
          </div>
          <Button type="submit" className="w-full" disabled={submitDisabled}>
            {isPending ? "登录中…" : "登录"}
          </Button>
        </form>
      </Card>
    </div>
  );
}

export default LoginPage;
