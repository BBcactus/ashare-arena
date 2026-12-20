/**
 * 用户管理弹窗（T2.5，parity #6）：
 * - 新建用户：密码 `type="password"` + 显示切换；密码留空自动生成，成功弹一次性凭据；
 * - 修改密码：自动生成 / 自定义两种模式、∨ 吊销 agent 凭据（默认勾选）；
 * - 删除用户：`ConfirmDialog` 输用户名确认（`requireText`），错误留在框内；
 * - 一次性凭据：只存 React 内存 state，关闭即丢，不进 URL / 缓存 / 日志。
 */
import * as React from "react";
import { Eye, EyeOff } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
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
  createPlatformUser,
  deletePlatformUser,
  resetPlatformUserPassword,
  type PlatformUser,
} from "@/lib/admin-api";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import {
  CREDENTIAL_REVOKED_NOTICE,
  DISPLAY_NAME_MAX_LEN,
  PASSWORD_MAX_LEN,
  USERNAME_MAX_LEN,
  canSubmitCreateUser,
  canSubmitResetPassword,
  createUserErrorText,
  createUserSuccessToast,
  credentialDescription,
  credentialFromCreate,
  credentialTitle,
  deleteImpactText,
  deleteUserErrorText,
  deleteUserSuccessToast,
  resetPasswordErrorText,
  type UserCredential,
} from "./users-model";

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
 * 不用 `Field` 包裹是因为切换按钮需要与 Input 同处相对定位容器；
 * label / hint 关联与 aria 属性在这里显式写全（等价于 `Field` 注入）。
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
  maxLength = PASSWORD_MAX_LEN,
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
/* 新建用户                                                                    */
/* -------------------------------------------------------------------------- */

export interface CreateUserDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly onCredential: (credential: UserCredential) => void;
}

interface CreateUserVariables {
  readonly username: string;
  readonly displayName: string;
  readonly password: string;
}

export function CreateUserDialog({
  open,
  onOpenChange,
  onCredential,
}: CreateUserDialogProps) {
  const [username, setUsername] = React.useState("");
  const [displayName, setDisplayName] = React.useState("");
  const [password, setPassword] = React.useState("");
  const [error, setError] = React.useState<string | null>(null);

  const resetFields = React.useCallback(() => {
    setUsername("");
    setDisplayName("");
    setPassword("");
    setError(null);
  }, []);

  React.useEffect(() => {
    // 每次打开都是一张干净的表单；关闭后不保留明文密码。
    if (open) resetFields();
  }, [open, resetFields]);

  const create = useAdminMutation<
    Awaited<ReturnType<typeof createPlatformUser>>,
    CreateUserVariables
  >({
    mutationFn: (vars) =>
      createPlatformUser({
        username: vars.username,
        display_name: vars.displayName,
        password: vars.password || undefined,
      }),
    invalidates: () => adminInvalidationKeys("users.create"),
    successToast: (_vars, data) =>
      data.temporary_password
        ? ""
        : createUserSuccessToast(data.user.username),
    toastOnError: false,
    onSuccess: (data, vars) => {
      const temporary = data.temporary_password;
      resetFields();
      onOpenChange(false);
      if (temporary) {
        onCredential(credentialFromCreate(vars.username, temporary));
      }
    },
    onError: (cause) => {
      setError(createUserErrorText(cause));
    },
  });

  const canSubmit = canSubmitCreateUser(username, password);
  const dirty = username !== "" || displayName !== "" || password !== "";

  const handleSubmit = () => {
    const trimmedUsername = username.trim();
    if (create.isPending || !canSubmit || trimmedUsername.length === 0) return;
    setError(null);
    create.mutate({
      username: trimmedUsername,
      displayName: displayName.trim(),
      password,
    });
  };

  return (
    <FormDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title="新建用户"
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
          htmlFor="user-username"
          required
          hint="3–32 个字符，创建后不可改名。"
        >
          <Input
            id="user-username"
            value={username}
            maxLength={USERNAME_MAX_LEN}
            autoComplete="off"
            spellCheck={false}
            placeholder="3–32 位"
            onChange={(event) => setUsername(event.target.value)}
          />
        </Field>
        <Field label="显示名" htmlFor="user-display-name">
          <Input
            id="user-display-name"
            value={displayName}
            maxLength={DISPLAY_NAME_MAX_LEN}
            autoComplete="off"
            placeholder="留空与用户名相同"
            onChange={(event) => setDisplayName(event.target.value)}
          />
        </Field>
        <PasswordField
          id="user-password"
          label="密码"
          value={password}
          onChange={setPassword}
          placeholder="留空自动生成"
          hint="留空自动生成临时密码，只显示一次；填写时至少 8 位。"
        />
      </div>
    </FormDialog>
  );
}

/* -------------------------------------------------------------------------- */
/* 修改密码                                                                    */
/* -------------------------------------------------------------------------- */

export interface ResetPasswordDialogProps {
  readonly target: PlatformUser | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onCredential: (credential: UserCredential) => void;
}

interface ResetPasswordVariables {
  readonly user: PlatformUser;
  readonly password?: string;
  readonly revokeAgentCredentials: boolean;
}

export function ResetPasswordDialog({
  target,
  onOpenChange,
  onCredential,
}: ResetPasswordDialogProps) {
  const [mode, setMode] = React.useState<"auto" | "custom">("auto");
  const [customPassword, setCustomPassword] = React.useState("");
  const [revokeAgentCredentials, setRevokeAgentCredentials] =
    React.useState(true);
  const [error, setError] = React.useState<string | null>(null);

  const targetId = target?.id ?? null;

  React.useEffect(() => {
    setMode("auto");
    setCustomPassword("");
    setRevokeAgentCredentials(true);
    setError(null);
  }, [targetId]);

  const reset = useAdminMutation<
    Awaited<ReturnType<typeof resetPlatformUserPassword>>,
    ResetPasswordVariables
  >({
    mutationFn: (vars) =>
      resetPlatformUserPassword(
        vars.user.id,
        vars.password,
        vars.revokeAgentCredentials,
      ),
    invalidates: (vars) =>
      adminInvalidationKeys("users.resetPassword", { userId: vars.user.id }),
    toastOnError: false,
    onSuccess: (data) => {
      setCustomPassword("");
      setError(null);
      onOpenChange(false);
      onCredential({
        username: data.user.username,
        password: data.password,
        generated: data.generated,
        agentCredentialsRevoked: data.agent_credentials_revoked,
      });
    },
    onError: (cause) => {
      setError(resetPasswordErrorText(cause));
    },
  });

  const canSubmit = canSubmitResetPassword(mode, customPassword);
  const dirty =
    customPassword !== "" || mode !== "auto" || !revokeAgentCredentials;

  const handleSubmit = () => {
    if (!target || reset.isPending || !canSubmit) return;
    setError(null);
    reset.mutate({
      user: target,
      password: mode === "custom" ? customPassword : undefined,
      revokeAgentCredentials,
    });
  };

  return (
    <FormDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title="修改密码"
      description={target?.username ?? ""}
      submitLabel="确认"
      pendingLabel="重置中…"
      isPending={reset.isPending}
      submitDisabled={!canSubmit}
      error={error}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <div className="space-y-4">
        <div
          role="group"
          aria-label="密码生成方式"
          className="flex items-center gap-1"
        >
          <Button
            type="button"
            size="sm"
            variant={mode === "auto" ? "secondary" : "ghost"}
            aria-pressed={mode === "auto"}
            disabled={reset.isPending}
            onClick={() => {
              setMode("auto");
              setError(null);
            }}
          >
            自动生成
          </Button>
          <Button
            type="button"
            size="sm"
            variant={mode === "custom" ? "secondary" : "ghost"}
            aria-pressed={mode === "custom"}
            disabled={reset.isPending}
            onClick={() => {
              setMode("custom");
              setError(null);
            }}
          >
            自定义
          </Button>
        </div>

        {mode === "auto" ? (
          <p className="text-sm text-muted-foreground">
            提交后生成随机密码，只显示一次。
          </p>
        ) : (
          <PasswordField
            id="user-new-password"
            label="新密码"
            value={customPassword}
            onChange={(value) => {
              setCustomPassword(value);
              setError(null);
            }}
            placeholder="至少 8 位"
            required
            disabled={reset.isPending}
          />
        )}

        <div className="flex items-start gap-2">
          <Checkbox
            id="user-revoke-agent-credentials"
            checked={revokeAgentCredentials}
            aria-describedby="user-revoke-agent-credentials-hint"
            disabled={reset.isPending}
            onChange={(event) => setRevokeAgentCredentials(event.target.checked)}
          />
          <div className="space-y-0.5">
            <Label htmlFor="user-revoke-agent-credentials">
              同时吊销该用户所有 agent 凭据
            </Label>
            <p
              id="user-revoke-agent-credentials-hint"
              className="text-sm text-muted-foreground"
            >
              勾选后名下所有 apikey 与未兑换配对码立即失效，agent
              需要重新接入；取消只让登录会话失效。
            </p>
          </div>
        </div>
      </div>
    </FormDialog>
  );
}

/* -------------------------------------------------------------------------- */
/* 删除用户                                                                    */
/* -------------------------------------------------------------------------- */

export interface DeleteUserDialogProps {
  readonly target: PlatformUser | null;
  readonly onOpenChange: (open: boolean) => void;
}

interface DeleteUserVariables {
  readonly user: PlatformUser;
  readonly confirmText: string;
}

export function DeleteUserDialog({
  target,
  onOpenChange,
}: DeleteUserDialogProps) {
  const [error, setError] = React.useState<string | null>(null);
  const targetId = target?.id ?? null;

  React.useEffect(() => {
    setError(null);
  }, [targetId]);

  const remove = useAdminMutation<
    Awaited<ReturnType<typeof deletePlatformUser>>,
    DeleteUserVariables
  >({
    mutationFn: (vars) => deletePlatformUser(vars.user.id, vars.confirmText),
    invalidates: (_vars) => adminInvalidationKeys("users.delete"),
    successToast: (vars) => deleteUserSuccessToast(vars.user.username),
    toastOnError: false,
    onSuccess: () => {
      setError(null);
      onOpenChange(false);
    },
    onError: (cause) => {
      setError(deleteUserErrorText(cause));
    },
  });

  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title={target ? `删除 ${target.username}` : "删除用户"}
      impact={target ? deleteImpactText(target) : ""}
      confirmLabel="删除"
      tone="danger"
      requireText={target?.username ?? ""}
      pendingLabel="删除中…"
      isPending={remove.isPending}
      error={error}
      onConfirm={({ confirmText }) => {
        if (!target || remove.isPending) return;
        setError(null);
        remove.mutate({ user: target, confirmText: confirmText.trim() });
      }}
    />
  );
}

/* -------------------------------------------------------------------------- */
/* 一次性凭据                                                                  */
/* -------------------------------------------------------------------------- */

export interface CredentialDialogProps {
  /** `null` = 关闭；凭据只在父组件内存 state，关闭即清空。 */
  readonly credential: UserCredential | null;
  readonly onOpenChange: (open: boolean) => void;
}

export function CredentialDialog({
  credential,
  onOpenChange,
}: CredentialDialogProps) {
  return (
    <Dialog
      open={credential !== null}
      onOpenChange={(next) => {
        if (!next) onOpenChange(false);
      }}
    >
      <DialogContent data-slot="credential-dialog" className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>
            {credentialTitle(credential?.generated ?? false)}
          </DialogTitle>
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
        {credential?.agentCredentialsRevoked ? (
          <p className="text-sm text-muted-foreground">
            {CREDENTIAL_REVOKED_NOTICE}
          </p>
        ) : null}
        <DialogFooter className="gap-2">
          <Button type="button" onClick={() => onOpenChange(false)}>
            我已保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
