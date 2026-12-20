/**
 * 管理员账号弹窗（T3.4，parity #22）：
 * - 新建管理员：`FormDialog`，密码 `type="password"` + 显示切换；留空自动生成，成功弹一次性凭据；
 * - 编辑管理员：`FormDialog`，最后启用的超管不能降级 / 停用（禁用 + 可见原因）；
 * - 重置密码 / 强制下线 / 删除：`ConfirmDialog`（删除输用户名），错误留在触发弹窗内；
 * - 一次性凭据：只存 React 内存 state，关闭即丢，不进 URL / 缓存 / 日志。
 */
import * as React from "react";
import { Eye, EyeOff } from "lucide-react";

import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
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
import {
  createManagedAdmin,
  deleteManagedAdmin,
  forceLogoutManagedAdmin,
  resetManagedAdminPassword,
  updateManagedAdmin,
  type AdminRoleOption,
  type ManagedAdmin,
} from "@/lib/admin-api";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import {
  ADMIN_DISPLAY_NAME_MAX_LEN,
  ADMIN_PASSWORD_MAX_LEN,
  ADMIN_STATUS_CHOICES,
  ADMIN_USERNAME_MAX_LEN,
  CREDENTIAL_TITLE,
  EMPTY_ADMIN_EDIT_FORM,
  adminEditFormFrom,
  adminRoleName,
  buildCreateAdminInput,
  buildUpdateAdminInput,
  canSubmitCreateAdmin,
  createAdminErrorText,
  createAdminSuccessToast,
  credentialDescription,
  deleteAdminErrorText,
  deleteAdminImpactText,
  deleteAdminSuccessToast,
  editDescription,
  editLockedReason,
  forceLogoutAdminErrorText,
  forceLogoutAdminImpactText,
  forceLogoutAdminSuccessToast,
  isAdminEditDirty,
  isEditRoleChoiceDisabled,
  isEditStatusChoiceDisabled,
  isLastSuperLocked,
  resetAdminPasswordErrorText,
  resetAdminPasswordImpactText,
  roleOptionDescription,
  resolveCreateRole,
  updateAdminErrorText,
  updateAdminSuccessToast,
  type AdminCredential,
  type AdminEditForm,
} from "./admins-model";

export interface PasswordFieldProps {
  readonly id: string;
  readonly label: string;
  readonly value: string;
  readonly onChange: (value: string) => void;
  readonly placeholder?: string;
  readonly hint?: React.ReactNode;
  readonly required?: boolean;
  readonly autoComplete?: string;
  readonly maxLength?: number;
  readonly disabled?: boolean;
}

/**
 * 带「显示/隐藏」切换的密码字段。
 * 切换按钮与 Input 同处相对定位容器，label / hint 关联与 aria 属性显式写全。
 */
export function PasswordField({
  id,
  label,
  value,
  onChange,
  placeholder,
  hint,
  required = false,
  autoComplete = "new-password",
  maxLength = ADMIN_PASSWORD_MAX_LEN,
  disabled = false,
}: PasswordFieldProps) {
  const [visible, setVisible] = React.useState(false);
  const hintId = hint ? `${id}-hint` : undefined;

  return (
    <div data-slot="field" className="space-y-1.5">
      <Label htmlFor={id} className="text-sm font-medium">
        {label}
        {required ? (
          <>
            <span className="ml-0.5 text-destructive" aria-hidden="true">
              *
            </span>
            <span className="sr-only">（必填）</span>
          </>
        ) : null}
      </Label>
      <div className="relative">
        <Input
          id={id}
          type={visible ? "text" : "password"}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          placeholder={placeholder}
          maxLength={maxLength}
          autoComplete={autoComplete}
          spellCheck={false}
          disabled={disabled}
          aria-describedby={hintId}
          className="pr-10"
        />
        <Button
          type="button"
          size="icon"
          variant="ghost"
          disabled={disabled}
          className="absolute right-0.5 top-1/2 size-8 -translate-y-1/2"
          aria-label={visible ? "隐藏密码" : "显示密码"}
          aria-pressed={visible}
          aria-controls={id}
          onClick={() => setVisible((current) => !current)}
        >
          {visible ? (
            <EyeOff className="size-4" aria-hidden="true" />
          ) : (
            <Eye className="size-4" aria-hidden="true" />
          )}
        </Button>
      </div>
      {hint ? (
        <p
          id={hintId}
          data-slot="field-hint"
          className="text-xs text-muted-foreground"
        >
          {hint}
        </p>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* 新建管理员                                                                  */
/* -------------------------------------------------------------------------- */

export interface CreateAdminDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly roles: readonly AdminRoleOption[];
  readonly onCredential: (credential: AdminCredential) => void;
}

interface CreateAdminVariables {
  readonly username: string;
  readonly displayName: string;
  readonly password: string;
  readonly role: string;
}

export function CreateAdminDialog({
  open,
  onOpenChange,
  roles,
  onCredential,
}: CreateAdminDialogProps) {
  const [username, setUsername] = React.useState("");
  const [displayName, setDisplayName] = React.useState("");
  const [password, setPassword] = React.useState("");
  const [selectedRole, setSelectedRole] = React.useState("");
  const [error, setError] = React.useState<string | null>(null);

  const resetFields = React.useCallback(() => {
    setUsername("");
    setDisplayName("");
    setPassword("");
    setSelectedRole("");
    setError(null);
  }, []);

  React.useEffect(() => {
    // 每次打开都是一张干净的表单；关闭后不保留明文密码。
    if (open) resetFields();
  }, [open, resetFields]);

  const create = useAdminMutation<
    Awaited<ReturnType<typeof createManagedAdmin>>,
    CreateAdminVariables
  >({
    mutationFn: (vars) =>
      createManagedAdmin(
        buildCreateAdminInput({
          username: vars.username,
          displayName: vars.displayName,
          password: vars.password,
          role: vars.role,
        }),
      ),
    invalidates: () => adminInvalidationKeys("admins.create"),
    successToast: (_vars, data) =>
      data.temporary_password
        ? ""
        : createAdminSuccessToast(data.admin.username),
    toastOnError: false,
    onSuccess: (data) => {
      const temporary = data.temporary_password;
      resetFields();
      onOpenChange(false);
      if (temporary) {
        onCredential({ username: data.admin.username, password: temporary });
      }
    },
    onError: (cause) => {
      setError(createAdminErrorText(cause));
    },
  });

  const effectiveRole = resolveCreateRole(selectedRole, roles);
  const canSubmit = canSubmitCreateAdmin(username, effectiveRole);
  const dirty =
    username !== "" ||
    displayName !== "" ||
    password !== "" ||
    selectedRole !== "";
  const selectedRoleDescription = roleOptionDescription(roles, effectiveRole);

  const handleSubmit = () => {
    if (create.isPending || !canSubmit) return;
    setError(null);
    create.mutate({
      username,
      displayName,
      password,
      role: effectiveRole,
    });
  };

  return (
    <FormDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title="新建管理员"
      description="密码留空自动生成，只显示一次。"
      submitLabel="创建"
      pendingLabel="创建中…"
      isPending={create.isPending}
      submitDisabled={!canSubmit}
      error={error}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <div className="space-y-4">
        <Field
          label="用户名"
          htmlFor="admin-username"
          required
          hint="3–64 个字符，创建后不可改名。"
        >
          <Input
            id="admin-username"
            value={username}
            maxLength={ADMIN_USERNAME_MAX_LEN}
            autoComplete="off"
            spellCheck={false}
            placeholder="3–64 位"
            onChange={(event) => setUsername(event.target.value)}
          />
        </Field>
        <Field label="显示名" htmlFor="admin-display-name">
          <Input
            id="admin-display-name"
            value={displayName}
            maxLength={ADMIN_DISPLAY_NAME_MAX_LEN}
            autoComplete="off"
            spellCheck={false}
            onChange={(event) => setDisplayName(event.target.value)}
          />
        </Field>
        <PasswordField
          id="admin-password"
          label="密码"
          value={password}
          onChange={setPassword}
          placeholder="留空自动生成"
        />
        <div className="space-y-1.5">
          <span
            id="admin-create-role-label"
            className="text-sm font-medium"
          >
            角色
          </span>
          <div
            role="group"
            aria-labelledby="admin-create-role-label"
            className="flex flex-wrap items-center gap-1"
          >
            {roles.map((role) => {
              const selected = role.name === effectiveRole;
              return (
                <Button
                  key={role.name}
                  type="button"
                  size="sm"
                  variant={selected ? "secondary" : "ghost"}
                  aria-pressed={selected}
                  disabled={create.isPending}
                  onClick={() => {
                    setSelectedRole(role.name);
                    setError(null);
                  }}
                >
                  {adminRoleName(role.name)}
                </Button>
              );
            })}
          </div>
          {selectedRoleDescription ? (
            <p
              data-slot="admin-role-description"
              className="text-xs text-muted-foreground"
            >
              {selectedRoleDescription}
            </p>
          ) : null}
        </div>
      </div>
    </FormDialog>
  );
}

/* -------------------------------------------------------------------------- */
/* 编辑管理员                                                                  */
/* -------------------------------------------------------------------------- */

export interface EditAdminDialogProps {
  readonly target: ManagedAdmin | null;
  readonly roles: readonly AdminRoleOption[];
  readonly activeSuperAdmins: number;
  readonly onOpenChange: (open: boolean) => void;
}

interface UpdateAdminVariables {
  readonly target: ManagedAdmin;
  readonly form: AdminEditForm;
}

export function EditAdminDialog({
  target,
  roles,
  activeSuperAdmins,
  onOpenChange,
}: EditAdminDialogProps) {
  const targetId = target?.id ?? null;
  const initialForm = (id: string | null, item: ManagedAdmin | null): AdminEditForm =>
    id !== null && item ? adminEditFormFrom(item) : EMPTY_ADMIN_EDIT_FORM;
  // 目标切换按 id 重置（含首帧 SSR 初始化）；列表刷新换了对象引用时不能把正在编辑的表单冲掉。
  const [formState, setFormState] = React.useState<{
    targetId: string | null;
    form: AdminEditForm;
    error: string | null;
  }>(() => ({
    targetId,
    form: initialForm(targetId, target),
    error: null,
  }));
  if (formState.targetId !== targetId) {
    setFormState({
      targetId,
      form: initialForm(targetId, target),
      error: null,
    });
  }
  const form =
    formState.targetId === targetId
      ? formState.form
      : initialForm(targetId, target);
  const error = formState.targetId === targetId ? formState.error : null;
  const setForm = (
    updater: AdminEditForm | ((current: AdminEditForm) => AdminEditForm),
  ) => {
    setFormState((current) => ({
      ...current,
      form:
        typeof updater === "function" ? updater(current.form) : updater,
    }));
  };
  const setError = (next: string | null) => {
    setFormState((current) => ({ ...current, error: next }));
  };

  const update = useAdminMutation<ManagedAdmin, UpdateAdminVariables>({
    mutationFn: (vars) =>
      updateManagedAdmin(
        vars.target.id,
        buildUpdateAdminInput(vars.target, vars.form),
      ),
    invalidates: (vars) =>
      adminInvalidationKeys("admins.update", { adminId: vars.target.id }),
    successToast: (vars) => updateAdminSuccessToast(vars.target.username),
    toastOnError: false,
    onSuccess: () => {
      setError(null);
      onOpenChange(false);
    },
    onError: (cause) => {
      setError(updateAdminErrorText(cause));
    },
  });

  const lastSuperLocked = isLastSuperLocked(target, activeSuperAdmins);
  const lockedReason = editLockedReason(lastSuperLocked);
  const dirty = target !== null && isAdminEditDirty(target, form);

  const handleSubmit = () => {
    if (!target || update.isPending || !dirty) return;
    setError(null);
    update.mutate({ target, form });
  };

  return (
    <FormDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title={target ? `编辑 ${target.username}` : "编辑管理员"}
      description={editDescription(lastSuperLocked)}
      submitLabel="保存"
      pendingLabel="保存中…"
      isPending={update.isPending}
      submitDisabled={!dirty}
      error={error}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <div className="space-y-4">
        <Field label="显示名" htmlFor="edit-display-name">
          <Input
            id="edit-display-name"
            value={form.displayName}
            maxLength={ADMIN_DISPLAY_NAME_MAX_LEN}
            autoComplete="off"
            spellCheck={false}
            disabled={update.isPending}
            onChange={(event) =>
              setForm((current) => ({
                ...current,
                displayName: event.target.value,
              }))
            }
          />
        </Field>
        <div className="space-y-1.5">
          <span id="admin-edit-role-label" className="text-sm font-medium">
            角色
          </span>
          <div
            role="group"
            aria-labelledby="admin-edit-role-label"
            className="flex flex-wrap items-center gap-1"
          >
            {roles.map((role) => {
              const selected = form.role === role.name;
              const name = adminRoleName(role.name);
              const lockedChoice = isEditRoleChoiceDisabled(
                lastSuperLocked,
                role.name,
              );
              const disabled = update.isPending || lockedChoice;
              return (
                <Button
                  key={role.name}
                  type="button"
                  size="sm"
                  variant={selected ? "secondary" : "ghost"}
                  aria-pressed={selected}
                  disabled={disabled}
                  title={lockedChoice ? lockedReason : undefined}
                  aria-label={
                    lockedChoice && lockedReason
                      ? `${name}（${lockedReason}）`
                      : undefined
                  }
                  onClick={() => {
                    setForm((current) => ({ ...current, role: role.name }));
                    setError(null);
                  }}
                >
                  {name}
                </Button>
              );
            })}
          </div>
        </div>
        <div className="space-y-1.5">
          <span id="admin-edit-status-label" className="text-sm font-medium">
            状态
          </span>
          <div
            role="group"
            aria-labelledby="admin-edit-status-label"
            className="flex flex-wrap items-center gap-1"
          >
            {ADMIN_STATUS_CHOICES.map((choice) => {
              const selected = form.status === choice.value;
              const lockedChoice = isEditStatusChoiceDisabled(
                lastSuperLocked,
                choice.value,
              );
              const disabled = update.isPending || lockedChoice;
              return (
                <Button
                  key={choice.value}
                  type="button"
                  size="sm"
                  variant={selected ? "secondary" : "ghost"}
                  aria-pressed={selected}
                  disabled={disabled}
                  title={lockedChoice ? lockedReason : undefined}
                  aria-label={
                    lockedChoice && lockedReason
                      ? `${choice.label}（${lockedReason}）`
                      : undefined
                  }
                  onClick={() => {
                    setForm((current) => ({
                      ...current,
                      status: choice.value,
                    }));
                    setError(null);
                  }}
                >
                  {choice.label}
                </Button>
              );
            })}
          </div>
        </div>
      </div>
    </FormDialog>
  );
}

/* -------------------------------------------------------------------------- */
/* 重置密码                                                                    */
/* -------------------------------------------------------------------------- */

export interface ResetAdminPasswordDialogProps {
  readonly target: ManagedAdmin | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onCredential: (credential: AdminCredential) => void;
}

interface ResetAdminPasswordVariables {
  readonly target: ManagedAdmin;
}

export function ResetAdminPasswordDialog({
  target,
  onOpenChange,
  onCredential,
}: ResetAdminPasswordDialogProps) {
  const [error, setError] = React.useState<string | null>(null);
  const targetId = target?.id ?? null;

  React.useEffect(() => {
    setError(null);
  }, [targetId]);

  const reset = useAdminMutation<
    Awaited<ReturnType<typeof resetManagedAdminPassword>>,
    ResetAdminPasswordVariables
  >({
    mutationFn: (vars) => resetManagedAdminPassword(vars.target.id),
    invalidates: (vars) =>
      adminInvalidationKeys("admins.resetPassword", {
        adminId: vars.target.id,
      }),
    toastOnError: false,
    onSuccess: (data) => {
      setError(null);
      onOpenChange(false);
      onCredential({
        username: data.admin.username,
        password: data.temporary_password,
      });
    },
    onError: (cause, vars) => {
      setError(resetAdminPasswordErrorText(vars.target.username, cause));
    },
  });

  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title={target ? `重置 ${target.username} 的密码` : "重置密码"}
      impact={resetAdminPasswordImpactText()}
      confirmLabel="重置密码"
      pendingLabel="重置中…"
      isPending={reset.isPending}
      error={error}
      onConfirm={() => {
        if (!target || reset.isPending) return;
        setError(null);
        reset.mutate({ target });
      }}
    />
  );
}

/* -------------------------------------------------------------------------- */
/* 强制下线                                                                    */
/* -------------------------------------------------------------------------- */

export interface ForceLogoutAdminDialogProps {
  readonly target: ManagedAdmin | null;
  readonly onOpenChange: (open: boolean) => void;
}

interface ForceLogoutAdminVariables {
  readonly target: ManagedAdmin;
}

export function ForceLogoutAdminDialog({
  target,
  onOpenChange,
}: ForceLogoutAdminDialogProps) {
  const [error, setError] = React.useState<string | null>(null);
  const targetId = target?.id ?? null;

  React.useEffect(() => {
    setError(null);
  }, [targetId]);

  const forceLogout = useAdminMutation<
    Awaited<ReturnType<typeof forceLogoutManagedAdmin>>,
    ForceLogoutAdminVariables
  >({
    mutationFn: (vars) => forceLogoutManagedAdmin(vars.target.id),
    invalidates: (vars) =>
      adminInvalidationKeys("admins.forceLogout", {
        adminId: vars.target.id,
      }),
    successToast: (vars, data) =>
      forceLogoutAdminSuccessToast(
        vars.target.username,
        data.revoked_sessions,
      ),
    toastOnError: false,
    onSuccess: () => {
      setError(null);
      onOpenChange(false);
    },
    onError: (cause, vars) => {
      setError(forceLogoutAdminErrorText(vars.target.username, cause));
    },
  });

  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title={target ? `强制下线 ${target.username}` : "强制下线"}
      impact={forceLogoutAdminImpactText()}
      confirmLabel="强制下线"
      pendingLabel="下线中…"
      isPending={forceLogout.isPending}
      error={error}
      onConfirm={() => {
        if (!target || forceLogout.isPending) return;
        setError(null);
        forceLogout.mutate({ target });
      }}
    />
  );
}

/* -------------------------------------------------------------------------- */
/* 删除管理员                                                                  */
/* -------------------------------------------------------------------------- */

export interface DeleteAdminDialogProps {
  readonly target: ManagedAdmin | null;
  readonly onOpenChange: (open: boolean) => void;
}

interface DeleteAdminVariables {
  readonly target: ManagedAdmin;
}

export function DeleteAdminDialog({
  target,
  onOpenChange,
}: DeleteAdminDialogProps) {
  const [error, setError] = React.useState<string | null>(null);
  const targetId = target?.id ?? null;

  React.useEffect(() => {
    setError(null);
  }, [targetId]);

  const remove = useAdminMutation<
    Awaited<ReturnType<typeof deleteManagedAdmin>>,
    DeleteAdminVariables
  >({
    mutationFn: (vars) => deleteManagedAdmin(vars.target.id),
    invalidates: () => adminInvalidationKeys("admins.delete"),
    successToast: (vars) => deleteAdminSuccessToast(vars.target.username),
    toastOnError: false,
    onSuccess: () => {
      setError(null);
      onOpenChange(false);
    },
    onError: (cause, vars) => {
      setError(deleteAdminErrorText(vars.target.username, cause));
    },
  });

  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title={target ? `删除 ${target.username}` : "删除管理员"}
      impact={target ? deleteAdminImpactText(target) : ""}
      confirmLabel="删除"
      tone="danger"
      requireText={target?.username ?? ""}
      pendingLabel="删除中…"
      isPending={remove.isPending}
      error={error}
      onConfirm={() => {
        if (!target || remove.isPending) return;
        setError(null);
        remove.mutate({ target });
      }}
    />
  );
}

/* -------------------------------------------------------------------------- */
/* 一次性凭据                                                                  */
/* -------------------------------------------------------------------------- */

export interface AdminCredentialDialogProps {
  /** `null` = 关闭；凭据只在父组件内存 state，关闭即清空。 */
  readonly credential: AdminCredential | null;
  readonly onOpenChange: (open: boolean) => void;
}

export function AdminCredentialDialog({
  credential,
  onOpenChange,
}: AdminCredentialDialogProps) {
  return (
    <Dialog
      open={credential !== null}
      onOpenChange={(next) => {
        if (!next) onOpenChange(false);
      }}
    >
      <DialogContent data-slot="credential-dialog" className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{CREDENTIAL_TITLE}</DialogTitle>
          <DialogDescription>
            {credential ? credentialDescription(credential.username) : ""}
          </DialogDescription>
        </DialogHeader>
        <div className="flex items-center gap-2">
          <Input
            data-slot="credential-password"
            readOnly
            value={credential?.password ?? ""}
            aria-label="一次性密码"
            autoComplete="off"
            spellCheck={false}
            className="font-mono"
          />
          <CopyButton value={credential?.password ?? ""} label="复制密码" />
        </div>
        <DialogFooter className="gap-2">
          <Button type="button" onClick={() => onOpenChange(false)}>
            我已保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
