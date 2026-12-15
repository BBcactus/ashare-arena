import { copyText } from "@/lib/clipboard";
import { PageHeader } from "@/components/layout/page-header";
import { ErrorState, EmptyState } from "@/components/market/data-state";
import { useState } from "react";
import { Plus } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";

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
  adminMeQueryOptions,
  createManagedAdmin,
  deleteManagedAdmin,
  forceLogoutManagedAdmin,
  listManagedAdmins,
  resetManagedAdminPassword,
  updateManagedAdmin,
  type ManagedAdmin,
} from "@/lib/admin-api";
import { adminRoleLabel } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

/* 角色中文名统一用 `lib/labels.ts` 的 `adminRoleLabel`（本页原写「超管/分析」，
   与侧边栏的「超级管理员/分析员」不一致）。 */
const roleLabel = adminRoleLabel;

/** 后端时间戳是 UTC ISO，按北京时间显示。 */
function formatLocal(iso: string | null) {
  return formatBeijingTime(iso, { date: true });
}

interface Credential {
  username: string;
  password: string;
}

interface EditForm {
  displayName: string;
  role: string;
  status: string;
}

export function AdminAdminsPage() {
  const queryClient = useQueryClient();
  const [keyword, setKeyword] = useState("");

  const [createOpen, setCreateOpen] = useState(false);
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [createRole, setCreateRole] = useState("");

  const [editTarget, setEditTarget] = useState<ManagedAdmin | null>(null);
  const [editForm, setEditForm] = useState<EditForm>({
    displayName: "",
    role: "",
    status: "active",
  });

  const [credential, setCredential] = useState<Credential | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ManagedAdmin | null>(null);
  const [confirmName, setConfirmName] = useState("");

  const admins = useQuery({
    queryKey: ["admin", "admins"],
    queryFn: listManagedAdmins,
  });
  const me = useQuery(adminMeQueryOptions);

  const roles = admins.data?.roles ?? [];
  const items = admins.data?.items ?? [];
  const selfId = me.data?.admin.id;
  const activeSuperAdmins = items.filter(
    (item) => item.role === "super_admin" && item.status === "active"
  ).length;

  const isSelf = (item: ManagedAdmin) => item.id === selfId;
  const isLastSuper = (item: ManagedAdmin) =>
    item.role === "super_admin" &&
    item.status === "active" &&
    activeSuperAdmins <= 1;

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "admins"] });

  const create = useMutation({
    mutationFn: () =>
      createManagedAdmin({
        username: username.trim(),
        display_name: displayName.trim(),
        password: password || undefined,
        role: createRole,
      }),
    onSuccess: (data) => {
      setCreateOpen(false);
      setUsername("");
      setDisplayName("");
      setPassword("");
      if (data.temporary_password) {
        setCredential({
          username: data.admin.username,
          password: data.temporary_password,
        });
      } else {
        toast.success(`已创建管理员 ${data.admin.username}`);
      }
      void refresh();
    },
  });

  const update = useMutation({
    mutationFn: (target: ManagedAdmin) => {
      const input: { display_name?: string; role?: string; status?: string } = {};
      const displayName = editForm.displayName.trim();
      if (displayName && displayName !== (target.display_name ?? "")) {
        input.display_name = displayName;
      }
      if (editForm.role && editForm.role !== target.role) {
        input.role = editForm.role;
      }
      if (editForm.status && editForm.status !== target.status) {
        input.status = editForm.status;
      }
      return updateManagedAdmin(target.id, input);
    },
    onSuccess: (_data, target) => {
      setEditTarget(null);
      toast.success(`已更新管理员 ${target.username}`);
      void refresh();
    },
  });

  const resetPassword = useMutation({
    mutationFn: (target: ManagedAdmin) => resetManagedAdminPassword(target.id),
    onSuccess: (data) => {
      setCredential({
        username: data.admin.username,
        password: data.temporary_password,
      });
      void refresh();
    },
  });

  const forceLogout = useMutation({
    mutationFn: (target: ManagedAdmin) => forceLogoutManagedAdmin(target.id),
    onSuccess: (data, target) => {
      toast.success(`已强制下线管理员 ${target.username}：${data.revoked_sessions} 个会话已下线`);
      void refresh();
    },
  });

  const remove = useMutation({
    mutationFn: (target: ManagedAdmin) => deleteManagedAdmin(target.id),
    onSuccess: (_data, target) => {
      setDeleteTarget(null);
      setConfirmName("");
      toast.success(`已删除管理员 ${target.username}`);
      void refresh();
    },
  });

  const filtered = items.filter((item) => {
    const key = keyword.trim().toLowerCase();
    if (!key) return true;
    return (
      item.username.toLowerCase().includes(key) ||
      (item.display_name ?? "").toLowerCase().includes(key) ||
      roleLabel(item.role).includes(key)
    );
  });

  const openCreate = () => {
    setCreateOpen(true);
    setCreateRole(
      roles.some((role) => role.name === "operator")
        ? "operator"
        : (roles[0]?.name ?? "")
    );
  };

  const openEdit = (item: ManagedAdmin) => {
    update.reset();
    setEditForm({
      displayName: item.display_name ?? "",
      role: item.role,
      status: item.status,
    });
    setEditTarget(item);
  };

  const displayNameChanged =
    editTarget !== null &&
    editForm.displayName.trim() !== "" &&
    editForm.displayName.trim() !== (editTarget.display_name ?? "");

  const editDirty = editTarget
    ? displayNameChanged ||
      editForm.role !== editTarget.role ||
      editForm.status !== editTarget.status
    : false;

  const lastSuperLocked = editTarget !== null && isLastSuper(editTarget);

  return (
    <div className="space-y-4">
      <PageHeader title="管理员账号" />
      <Card>
        <CardHeaderRow>
          <CardTitle>管理员</CardTitle>
          <div className="flex items-center gap-2">
            <Input
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              placeholder="用户名 / 显示名 / 角色"
              className="h-8 w-52"
            />
            <Button size="sm" onClick={openCreate}>
              <Plus />
              新建管理员
            </Button>
          </div>
        </CardHeaderRow>
        <CardContent>
          {admins.isPending ? (
            <div className="space-y-2">
              {Array.from({ length: 4 }).map((_, index) => (
                <Skeleton key={index} className="h-10 w-full" />
              ))}
            </div>
          ) : admins.isError ? (
            <ErrorState message={adminErrorMessage(admins.error)} onRetry={() => void admins.refetch()} />
          ) : filtered.length === 0 ? (
            <EmptyState message="没有匹配的管理员" />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>管理员</TableHead>
                  <TableHead>角色</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>最近登录</TableHead>
                  <TableHead>创建</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filtered.map((item) => {
                  const locked = isLastSuper(item);
                  const self = isSelf(item);
                  return (
                    <TableRow key={item.id}>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <span className="text-sm font-medium">{item.username}</span>
                          {self ? <Badge variant="outline">我</Badge> : null}
                        </div>
                        {item.display_name ? (
                          <div className="text-[11px] text-muted-foreground">
                            {item.display_name}
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell>
                        <div className="text-sm">{roleLabel(item.role)}</div>
                        {item.role_description ? (
                          <div className="text-[11px] text-muted-foreground">
                            {item.role_description}
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={item.status === "active" ? "secondary" : "outline"}
                        >
                          {item.status === "active" ? "正常" : "已停用"}
                        </Badge>
                        {item.locked_until ? (
                          <div className="text-[11px] text-muted-foreground">
                            锁定至 {formatLocal(item.locked_until)}
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell className="text-sm text-muted-foreground">
                        {formatLocal(item.last_login_at)}
                      </TableCell>
                      <TableCell className="text-sm text-muted-foreground">
                        {formatLocal(item.created_at)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        <div className="flex flex-wrap justify-end gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={update.isPending}
                            onClick={() => openEdit(item)}
                          >
                            编辑
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={resetPassword.isPending}
                            onClick={() => resetPassword.mutate(item)}
                          >
                            重置密码
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={forceLogout.isPending}
                            onClick={() => forceLogout.mutate(item)}
                          >
                            强制登出
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="text-destructive"
                            disabled={self || locked || remove.isPending}
                            title={
                              self
                                ? "不能删除自己"
                                : locked
                                  ? "不能删除最后一个启用中的超管"
                                  : undefined
                            }
                            onClick={() => {
                              remove.reset();
                              setConfirmName("");
                              setDeleteTarget(item);
                            }}
                          >
                            删除
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
          {resetPassword.isError ? (
            <p className="pt-2 text-sm text-destructive" role="alert">
              {`重置密码失败（${resetPassword.variables?.username ?? "管理员"}）：${adminErrorMessage(resetPassword.error)}`}
            </p>
          ) : null}
          {forceLogout.isError ? (
            <p className="pt-2 text-sm text-destructive" role="alert">
              {`强制下线失败（${forceLogout.variables?.username ?? "管理员"}）：${adminErrorMessage(forceLogout.error)}`}
            </p>
          ) : null}
          {remove.isError ? (
            <p className="pt-2 text-sm text-destructive" role="alert">
              {`删除失败（${remove.variables?.username ?? "管理员"}）：${adminErrorMessage(remove.error)}`}
            </p>
          ) : null}
        </CardContent>
      </Card>

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>新建管理员</DialogTitle>
            <DialogDescription>密码留空自动生成，只显示一次。</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label htmlFor="admin-username">用户名</Label>
              <Input
                id="admin-username"
                value={username}
                maxLength={64}
                autoComplete="off"
                onChange={(event) => setUsername(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="admin-display-name">显示名</Label>
              <Input
                id="admin-display-name"
                value={displayName}
                maxLength={64}
                autoComplete="off"
                onChange={(event) => setDisplayName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="admin-password">密码</Label>
              <Input
                id="admin-password"
                value={password}
                maxLength={256}
                autoComplete="new-password"
                placeholder="留空自动生成"
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label>角色</Label>
              <div className="flex flex-wrap gap-1">
                {roles.map((role) => (
                  <Button
                    key={role.name}
                    type="button"
                    size="sm"
                    variant={createRole === role.name ? "default" : "outline"}
                    onClick={() => setCreateRole(role.name)}
                  >
                    {roleLabel(role.name)}
                  </Button>
                ))}
              </div>
            </div>
          </div>
          {create.isError && (
            <p className="text-sm text-destructive">
              {`创建失败：${adminErrorMessage(create.error)}`}
            </p>
          )}
          <DialogFooter>
            <Button
              disabled={
                create.isPending ||
                username.trim().length < 3 ||
                !createRole
              }
              onClick={() => create.mutate()}
            >
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={editTarget !== null}
        onOpenChange={(open) => {
          if (!open) setEditTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>编辑 {editTarget?.username}</DialogTitle>
            <DialogDescription>
              {lastSuperLocked
                ? "这是最后一个启用中的超管，不能降级或停用。"
                : "改动立即生效，下一次请求按新角色判定权限。"}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label htmlFor="edit-display-name">显示名</Label>
              <Input
                id="edit-display-name"
                value={editForm.displayName}
                maxLength={64}
                autoComplete="off"
                onChange={(event) =>
                  setEditForm((form) => ({
                    ...form,
                    displayName: event.target.value,
                  }))
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label>角色</Label>
              <div className="flex flex-wrap gap-1">
                {roles.map((role) => {
                  const lockedChoice =
                    lastSuperLocked && role.name !== "super_admin";
                  return (
                    <Button
                      key={role.name}
                      type="button"
                      size="sm"
                      variant={editForm.role === role.name ? "default" : "outline"}
                      disabled={lockedChoice}
                      onClick={() =>
                        setEditForm((form) => ({ ...form, role: role.name }))
                      }
                    >
                      {roleLabel(role.name)}
                    </Button>
                  );
                })}
              </div>
            </div>
            <div className="space-y-1.5">
              <Label>状态</Label>
              <div className="flex gap-1">
                <Button
                  type="button"
                  size="sm"
                  variant={editForm.status === "active" ? "default" : "outline"}
                  onClick={() =>
                    setEditForm((form) => ({ ...form, status: "active" }))
                  }
                >
                  正常
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={
                    editForm.status === "disabled" ? "default" : "outline"
                  }
                  disabled={lastSuperLocked}
                  onClick={() =>
                    setEditForm((form) => ({ ...form, status: "disabled" }))
                  }
                >
                  停用
                </Button>
              </div>
            </div>
          </div>
          {update.isError && (
            <p className="text-sm text-destructive">
              {`更新失败：${adminErrorMessage(update.error)}`}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditTarget(null)}>
              取消
            </Button>
            <Button
              disabled={update.isPending || !editDirty}
              onClick={() => {
                if (editTarget) update.mutate(editTarget);
              }}
            >
              保存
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
            <DialogTitle>一次性密码</DialogTitle>
            <DialogDescription>
              {credential?.username} 的临时密码，关闭后不再显示；登录后需改密。
            </DialogDescription>
          </DialogHeader>
          <div className="flex items-center gap-2">
            <Input
              readOnly
              value={credential?.password ?? ""}
              className="font-mono"
            />
            <Button
              variant="outline"
              onClick={() => {
                if (credential)
                  void copyText(credential.password);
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
              账号与其全部会话一起删除，不可恢复。
              {deleteTarget?.role === "super_admin"
                ? "若这是最后一个启用中的超管，后端会拒绝。"
                : ""}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="admin-delete-confirm">输入用户名确认</Label>
            <Input
              id="admin-delete-confirm"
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
