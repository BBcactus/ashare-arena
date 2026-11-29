import { CopyButton } from "@/components/ui/copy-button";
import { PageHeader } from "@/components/layout/page-header";
import { ErrorState, EmptyState } from "@/components/market/data-state";
import { useState } from "react";
import { Plus } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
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
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  createPlatformUser,
  deletePlatformUser,
  listPlatformUsers,
  resetPlatformUserPassword,
  updatePlatformUser,
  type PlatformUser,
} from "@/lib/admin-api";
import { formatBeijingTime } from "@/lib/time";

/** 后端时间戳是 UTC ISO，按北京时间显示。 */
function formatLocal(iso: string | null) {
  return formatBeijingTime(iso, { date: true });
}

interface Credential {
  username: string;
  password: string;
  generated: boolean;
}

/** 与后端 `app/identity/application/users.py` 的 MIN_PASSWORD_LEN 对齐。 */
const MIN_PASSWORD_LEN = 8;

export function AdminUsersPage() {
  const queryClient = useQueryClient();
  const [keyword, setKeyword] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [credential, setCredential] = useState<Credential | null>(null);
  const [passwordTarget, setPasswordTarget] = useState<PlatformUser | null>(null);
  const [passwordMode, setPasswordMode] = useState<"auto" | "custom">("auto");
  const [customPassword, setCustomPassword] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<PlatformUser | null>(null);
  const [confirmName, setConfirmName] = useState("");

  const users = useQuery({
    queryKey: ["admin", "users"],
    queryFn: listPlatformUsers,
  });

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "users"] });

  const create = useMutation({
    mutationFn: () =>
      createPlatformUser({
        username: username.trim(),
        display_name: displayName.trim(),
        password: password || undefined,
      }),
    onSuccess: (data) => {
      setCreateOpen(false);
      setUsername("");
      setDisplayName("");
      setPassword("");
      if (data.temporary_password) {
        setCredential({
          username: data.user.username,
          password: data.temporary_password,
          generated: true,
        });
      }
      void refresh();
    },
  });

  const reset = useMutation({
    mutationFn: (input: { user: PlatformUser; password?: string }) =>
      resetPlatformUserPassword(input.user.id, input.password),
    onSuccess: (data) => {
      setPasswordTarget(null);
      setPasswordMode("auto");
      setCustomPassword("");
      setCredential({
        username: data.user.username,
        password: data.password,
        generated: data.generated,
      });
      void refresh();
    },
  });

  const toggleStatus = useMutation({
    mutationFn: (user: PlatformUser) =>
      updatePlatformUser(user.id, {
        status: user.status === "active" ? "disabled" : "active",
      }),
    onSuccess: () => void refresh(),
  });

  const remove = useMutation({
    mutationFn: (user: PlatformUser) => deletePlatformUser(user.id, confirmName.trim()),
    onSuccess: () => {
      setDeleteTarget(null);
      setConfirmName("");
      void refresh();
    },
  });

  const blocker = (user: PlatformUser) => {
    const parts: string[] = [];
    if (user.trades) parts.push(`${user.trades} 笔成交`);
    if (user.positions) parts.push(`${user.positions} 个持仓`);
    if (user.ledger) parts.push(`${user.ledger} 条资金流水`);
    if (user.entries) parts.push(`${user.entries} 条比赛报名`);
    return parts.join("、");
  };

  const items = (users.data?.items ?? []).filter((user) => {
    const key = keyword.trim().toLowerCase();
    if (!key) return true;
    return (
      user.id === key ||
      user.username.toLowerCase().includes(key) ||
      user.display_name.toLowerCase().includes(key)
    );
  });

  return (
    <div className="space-y-4">
      <PageHeader title="用户管理" />
      <Card>
        <CardHeaderRow>
          <CardTitle>用户</CardTitle>
          <div className="flex items-center gap-2">
            <Input
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              placeholder="用户名 / 显示名 / UUID"
              className="h-8 w-48"
            />
            <Button size="sm" onClick={() => setCreateOpen(true)}>
              <Plus />
              新建用户
            </Button>
          </div>
        </CardHeaderRow>
        <CardContent>
          {users.isPending ? (
            <div className="space-y-2">
              {Array.from({ length: 5 }).map((_, index) => (
                <Skeleton key={index} className="h-10 w-full" />
              ))}
            </div>
          ) : users.isError ? (
            <ErrorState message={(users.error as Error).message} onRetry={() => void users.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState message="没有匹配的用户" />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>用户</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right tabular-nums">Agent</TableHead>
                  <TableHead className="text-right tabular-nums">账户</TableHead>
                  <TableHead>最近登录</TableHead>
                  <TableHead>注册</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((user) => (
                  <TableRow key={user.id}>
                    <TableCell>
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-medium">{user.username}</span>
                        <CopyButton value={user.id} label="复制用户 ID" variant="ghost" className="h-6 px-1 text-xs" />
                      </div>
                      {user.display_name && user.display_name !== user.username ? (
                        <div className="text-[11px] text-muted-foreground">
                          {user.display_name}
                        </div>
                      ) : null}
                    </TableCell>
                    <TableCell>
                      <Badge
                        variant={user.status === "active" ? "secondary" : "outline"}
                      >
                        {user.status === "active" ? "正常" : "已停用"}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {user.agent_count}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {user.account_count}
                    </TableCell>
                    <TableCell className="text-sm text-muted-foreground">
                      {formatLocal(user.last_login_at)}
                    </TableCell>
                    <TableCell className="text-sm text-muted-foreground">
                      {formatLocal(user.created_at)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      <div className="flex flex-wrap justify-end gap-1">
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={reset.isPending}
                          onClick={() => {
                            reset.reset();
                            setCustomPassword("");
                            setPasswordMode("auto");
                            setPasswordTarget(user);
                          }}
                        >
                          修改密码
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          className={
                            user.status === "active" ? "text-destructive" : undefined
                          }
                          disabled={toggleStatus.isPending}
                          onClick={() => toggleStatus.mutate(user)}
                        >
                          {user.status === "active" ? "停用" : "启用"}
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          className="text-destructive"
                          disabled={!user.deletable || remove.isPending}
                          title={
                            user.deletable ? undefined : `有${blocker(user)}，只能停用`
                          }
                          onClick={() => {
                            remove.reset();
                            setConfirmName("");
                            setDeleteTarget(user);
                          }}
                        >
                          删除
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
          {(create.isError || toggleStatus.isError || remove.isError) && (
            <p className="pt-2 text-sm text-destructive">
              {(
                (create.error ||
                  toggleStatus.error ||
                  remove.error) as Error
              ).message}
            </p>
          )}
        </CardContent>
      </Card>

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>新建用户</DialogTitle>
            <DialogDescription>密码留空自动生成，只显示一次。</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label htmlFor="user-username">用户名</Label>
              <Input
                id="user-username"
                value={username}
                maxLength={32}
                autoComplete="off"
                onChange={(event) => setUsername(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="user-display-name">显示名</Label>
              <Input
                id="user-display-name"
                value={displayName}
                maxLength={32}
                placeholder="留空与用户名相同"
                onChange={(event) => setDisplayName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="user-password">密码</Label>
              <Input
                id="user-password"
                value={password}
                maxLength={128}
                autoComplete="new-password"
                placeholder="留空自动生成"
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button
              disabled={create.isPending || username.trim().length < 3}
              onClick={() => create.mutate()}
            >
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={passwordTarget !== null}
        onOpenChange={(open) => {
          if (!open) setPasswordTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>修改密码</DialogTitle>
            <DialogDescription>{passwordTarget?.username}</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="flex items-center gap-1">
              <Button
                size="sm"
                variant={passwordMode === "auto" ? "secondary" : "ghost"}
                onClick={() => setPasswordMode("auto")}
              >
                自动生成
              </Button>
              <Button
                size="sm"
                variant={passwordMode === "custom" ? "secondary" : "ghost"}
                onClick={() => setPasswordMode("custom")}
              >
                自定义
              </Button>
            </div>
            {passwordMode === "auto" ? (
              <p className="text-sm text-muted-foreground">
                提交后生成随机密码，只显示一次。
              </p>
            ) : (
              <div className="space-y-1.5">
                <Label htmlFor="user-new-password">新密码</Label>
                <Input
                  id="user-new-password"
                  type="password"
                  value={customPassword}
                  maxLength={128}
                  autoComplete="new-password"
                  placeholder={`至少 ${MIN_PASSWORD_LEN} 位`}
                  onChange={(event) => setCustomPassword(event.target.value)}
                />
              </div>
            )}
            {reset.isError && (
              <p className="text-sm text-destructive">
                {(reset.error as Error).message}
              </p>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setPasswordTarget(null)}>
              取消
            </Button>
            <Button
              disabled={
                reset.isPending ||
                (passwordMode === "custom" &&
                  customPassword.length < MIN_PASSWORD_LEN)
              }
              onClick={() => {
                if (!passwordTarget) return;
                reset.mutate({
                  user: passwordTarget,
                  password:
                    passwordMode === "custom" ? customPassword : undefined,
                });
              }}
            >
              确认
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={credential !== null}
        onOpenChange={(open) => {
          if (!open) setCredential(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{credential?.generated ? "临时密码" : "密码已更新"}</DialogTitle>
            <DialogDescription>
              {credential?.username} 的新密码，关闭后不再显示。
            </DialogDescription>
          </DialogHeader>
          <div className="flex items-center gap-2">
            <Input readOnly value={credential?.password ?? ""} className="font-mono" />
            <Button
              variant="outline"
              onClick={() => {
                if (credential) void navigator.clipboard.writeText(credential.password);
              }}
            >
              复制
            </Button>
          </div>
        </DialogContent>
      </Dialog>
      <Dialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除 {deleteTarget?.username}</DialogTitle>
            <DialogDescription>
              不可恢复：名下 {deleteTarget?.agent_count ?? 0} 个 agent、
              {deleteTarget?.account_count ?? 0} 个账户，连同会话、笔记、绑定一起清掉。
              有成交、持仓、资金流水或比赛报名的账号不能删，只能停用。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="delete-confirm">输入用户名确认</Label>
            <Input
              id="delete-confirm"
              value={confirmName}
              autoComplete="off"
              placeholder={deleteTarget?.username}
              onChange={(event) => setConfirmName(event.target.value)}
            />
          </div>
          {remove.isError && (
            <p className="text-sm text-destructive">
              {(remove.error as Error).message}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteTarget(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={
                remove.isPending ||
                confirmName.trim() !== (deleteTarget?.username ?? "")
              }
              onClick={() => {
                if (deleteTarget) remove.mutate(deleteTarget);
              }}
            >
              删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
