export const MIN_PASSWORD_LENGTH = 12;

export interface PasswordChangeInput {
  readonly oldPassword: string;
  readonly newPassword: string;
  readonly confirm: string;
}

/**
 * 修改密码表单的本地校验（对话框与强制改密共用）。
 * 返回第一条错误文案；全部通过返回 `null`。服务端仍会再做一次校验。
 */
export function validatePasswordChange(input: PasswordChangeInput): string | null {
  if (!input.oldPassword) return "请输入当前密码";
  if (input.newPassword.length < MIN_PASSWORD_LENGTH) {
    return `新密码至少 ${MIN_PASSWORD_LENGTH} 位`;
  }
  if (input.newPassword !== input.confirm) return "两次输入的新密码不一致";
  return null;
}
