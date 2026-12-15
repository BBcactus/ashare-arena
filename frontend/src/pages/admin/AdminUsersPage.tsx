import { copyText } from "@/lib/clipboard";
import { RowActions, TableIdentity, TableTime } from "@/components/admin/table-presentation";
import { SearchInput } from "@/components/ui/search-input";
import { PageHeader } from "@/components/layout/page-header";
import { ErrorState, EmptyState, TableSkeleton } from "@/components/market/data-state";
import { useState } from "react";
import { Plus } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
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

interface Credential {
  username: string;
  password: string;
  generated: boolean;
  agentCredentialsRevoked: boolean;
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
  const [revokeAgentCredentials, setRevokeAgentCredentials] = useState(true);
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
          agentCredentialsRevoked: false,
        });
      } else {
        toast.success(`已创建用户 ${data.user.username}`);
      }
      void refresh();
    },
  });

  const reset = useMutation({
    mutationFn: (input: {
      user: PlatformUser;
      password?: string;
      revokeAgentCredentials: boolean;
    }) =>
      resetPlatformUserPassword(
        input.user.id,
        input.password,
        input.revokeAgentCredentials
      ),
    onSuccess: (data) => {
      setPasswordTarget(null);
      setPasswordMode("auto");
      setCustomPassword("");
      setRevokeAgentCredentials(true);
      setCredential({
        username: data.user.username,
        password: data.password,
        generated: data.generated,
        agentCredentialsRevoked: data.agent_credentials_revoked,
      });
      void refresh();
    },
  });

  const toggleStatus = useMutation({
    mutationFn: (user: PlatformUser) =>
      updatePlatformUser(user.id, {
        status: user.status === "active" ? "disabled" : "active",
      }),
    onSuccess: (_data, user) => {
      toast.success(
        user.status === "active"
          ? `已停用用户 ${user.username}，该用户不能再登录`
          : `已启用用户 ${user.username}，可以重新登录`
      );
      void refresh();
    },
  });

  const remove = useMutation({
    mutationFn: (user: PlatformUser) => deletePlatformUser(user.id, confirmName.trim()),
    onSuccess: (_data, user) => {
      setDeleteTarget(null);
      setConfirmName("");
      toast.success(`已删除用户 ${user.username}`);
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
          <CardTitle className="text-sm">用户 <span className="ml-1 text-muted-foreground font-normal">{items.length}</span></CardTitle>
          <div className="flex flex-wrap items-center gap-2">
            <SearchInput
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              placeholder="搜索用户名 / 显示名 / ID"
              aria-label="搜索用户"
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
            <TableSkeleton rows={6} />
          ) : users.isError ? (
            <ErrorState message={adminErrorMessage(users.error)} onRetry={() => void users.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState message="没有匹配的用户" />
          ) : (
            <Table mobileLayout="cards" className="table-fixed min-w-[740px]">
              <TableHeader>
                <TableRow>
                  <TableHead className="w-[28%]">用户</TableHead>
                  <TableHead className="w-[80px]">状态</TableHead>
                  <TableHead className="w-[65px] text-right">Agent</TableHead>
                  <TableHead className="w-[65px] text-right">账户</TableHead>
                  <TableHead className="w-[135px]">最近登录</TableHead>
                  <TableHead className="w-[135px]">注册</TableHead>
                  <TableHead className="w-[64px] text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((user) => (
                  <TableRow key={user.id}>
                    <TableCell>
                      <TableIdentity name={user.username} id={user.id} subtitle={user.display_name !== user.username ? user.display_name : undefined} />
                    </TableCell>
                    <TableCell label="状态">
                      <Badge
                        variant={user.status === "active" ? "secondary" : "outline"}
                      >
                        {user.status === "active" ? "正常" : "已停用"}
                      </Badge>
                    </TableCell>
                    <TableCell label="Agent" className="text-right tabular-nums">
                      {user.agent_count}
                    </TableCell>
                    <TableCell label="账户" className="text-right tabular-nums">
                      {user.account_count}
                    </TableCell>
                    <TableCell label="最近登录">
                      <TableTime value={user.last_login_at} />
                    </TableCell>
                    <TableCell label="注册时间">
                      <TableTime value={user.created_at} />
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      <RowActions label={user.username} actions={[
                        { label: "修改密码", disabled: reset.isPending, onSelect: () => { reset.reset(); setCustomPassword(""); setPasswordMode("auto"); setRevokeAgentCredentials(true); setPasswordTarget(user); } },
                        { label: user.status === "active" ? "停用" : "启用", destructive: user.status === "active", disabled: toggleStatus.isPending, onSelect: () => toggleStatus.mutate(user) },
                        { label: "删除", destructive: true, disabled: !user.deletable || remove.isPending, title: user.deletable ? undefined : `有${blocker(user)}，只能停用`, onSelect: () => { remove.reset(); setConfirmName(""); setDeleteTarget(user); } },
                      ]} />
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
          {create.isError ? (
            <p className="pt-2 text-sm text-destructive" role="alert">
              {`创建用户失败：${adminErrorMessage(create.error)}`}
            </p>
          ) : null}
          {toggleStatus.isError ? (
            <p className="pt-2 text-sm text-destructive" role="alert">
              {`${toggleStatus.variables?.status === "active" ? "停用" : "启用"}失败（${toggleStatus.variables?.username ?? "用户"}）：${adminErrorMessage(toggleStatus.error)}`}
            </p>
          ) : null}
          {remove.isError ? (
            <p className="pt-2 text-sm text-destructive" role="alert">
              {`删除失败（${remove.variables?.username ?? "用户"}）：${adminErrorMessage(remove.error)}`}
            </p>
          ) : null}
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
            <DialogClose asChild>
              <Button variant="outline" disabled={create.isPending}>
                取消
              </Button>
            </DialogClose>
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
            <div className="flex items-start gap-2">
              <Checkbox
                id="user-revoke-agent-credentials"
                checked={revokeAgentCredentials}
                onChange={(event) =>
                  setRevokeAgentCredentials(event.target.checked)
                }
              />
              <div className="space-y-0.5">
                <Label htmlFor="user-revoke-agent-credentials">
                  同时吊销该用户所有 agent 凭据
                </Label>
                <p className="text-sm text-muted-foreground">
                  勾选后名下所有 apikey 与未兑换配对码立即失效，agent
                  需要重新接入；取消只让登录会话失效。
                </p>
              </div>
            </div>
            {reset.isError && (
              <p className="text-sm text-destructive">
                {`重置密码失败：${adminErrorMessage(reset.error)}`}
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
                  revokeAgentCredentials,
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
                if (credential) void copyText(credential.password);
              }}
            >
              复制
            </Button>
          </div>
          {credential?.agentCredentialsRevoked && (
            <p className="text-sm text-muted-foreground">
              该用户名下 agent 的 apikey 与未兑换配对码已失效，需要重新接入。
            </p>
          )}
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
              {`删除失败：${adminErrorMessage(remove.error)}`}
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
