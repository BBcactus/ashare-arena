/**
 * 发送测试通知弹窗（T3.1 / parity #17）：`FormDialog` + 收件人 UUID 校验 + 级别选择。
 *
 * - 收件人留空 = 发给自己（后端按当前管理员用户名匹配）；填了就必须是完整 UUID，
 *   非法时字段下即时 `role="alert"` 并禁用提交；
 * - 成功后 `useAdminMutation` 失效 `notifications.*`（列表/统计/通道 + 审计 + 总览）；
 * - 失败把 `adminErrorMessage` 包成「发送失败：…」显示在弹窗底部，保留已填内容。
 */
import * as React from "react";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { sendAdminTestNotification, type AdminTestNotificationResult } from "@/lib/admin-api";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import {
  DEFAULT_TEST_SEVERITY,
  RECIPIENT_TEST_ERROR,
  SEVERITY_FILTER_ALL,
  SEVERITY_FILTER_OPTIONS,
  parseSeverityFilter,
  sendTestErrorText,
  sendTestSuccessToast,
  testRecipientState,
} from "./notifications-model";

export interface TestNotificationVariables {
  readonly recipientUserId?: string;
  readonly severity: number;
}

export interface TestNotificationDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
}

const TEST_SEVERITY_OPTIONS = SEVERITY_FILTER_OPTIONS.filter(
  (option) => option.value !== SEVERITY_FILTER_ALL,
);
const DEFAULT_SEVERITY_RAW = String(DEFAULT_TEST_SEVERITY);

export function TestNotificationDialog({
  open,
  onOpenChange,
}: TestNotificationDialogProps) {
  const [recipient, setRecipient] = React.useState("");
  const [severityRaw, setSeverityRaw] = React.useState(DEFAULT_SEVERITY_RAW);

  const mutation = useAdminMutation<AdminTestNotificationResult, TestNotificationVariables>({
    mutationFn: (input) =>
      sendAdminTestNotification({
        recipient_user_id: input.recipientUserId,
        severity: input.severity,
      }),
    invalidates: () => adminInvalidationKeys("notifications.sendTest"),
    successToast: (_vars, data) => sendTestSuccessToast(data),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  const wasOpenRef = React.useRef(false);
  React.useEffect(() => {
    if (open && !wasOpenRef.current) {
      setRecipient("");
      setSeverityRaw(DEFAULT_SEVERITY_RAW);
      mutation.reset();
    }
    wasOpenRef.current = open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const recipientState = testRecipientState(recipient);
  const severity = parseSeverityFilter(severityRaw) ?? DEFAULT_TEST_SEVERITY;
  const dirty = recipient.trim() !== "" || severityRaw !== DEFAULT_SEVERITY_RAW;

  const handleSubmit = () => {
    if (mutation.isPending) return;
    if (!recipientState.valid) return;
    mutation.reset();
    mutation.mutate({
      recipientUserId: recipientState.recipientUserId,
      severity,
    });
  };

  return (
    <FormDialog
      open={open}
      onOpenChange={onOpenChange}
      title="发送测试通知"
      description="收件人留空则发给自己。"
      submitLabel="发送测试通知"
      pendingLabel="发送中…"
      isPending={mutation.isPending}
      submitDisabled={!recipientState.valid}
      error={mutation.isError ? sendTestErrorText(mutation.error) : null}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <Field
        label="收件人 UUID"
        htmlFor="notification-test-recipient"
        error={recipientState.valid ? undefined : RECIPIENT_TEST_ERROR}
      >
        <Input
          type="text"
          value={recipient}
          placeholder="收件人 UUID（默认自己）"
          autoComplete="off"
          spellCheck={false}
          className="font-mono text-xs md:text-xs"
          onChange={(event) => {
            setRecipient(event.target.value);
            if (mutation.isError) mutation.reset();
          }}
        />
      </Field>
      <Field label="级别" htmlFor="notification-test-severity">
        <Select
          id="notification-test-severity"
          value={severityRaw}
          className="h-8 text-xs md:text-xs"
          onChange={(event) => {
            setSeverityRaw(event.target.value);
            if (mutation.isError) mutation.reset();
          }}
        >
          {TEST_SEVERITY_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </Select>
      </Field>
    </FormDialog>
  );
}
