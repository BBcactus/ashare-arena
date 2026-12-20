/**
 * 通知详情抽屉（T3.1 / parity #17）：只读展示标题、徽章、正文、元信息与 JSON payload。
 *
 * 与旧页一样按行点击打开；关掉即清空选中项。内容不写额外说明，
 * 元信息用 `KeyValueList` 对齐，payload 原样 `<pre>`，便于排查事件与投递问题。
 */
import type { AdminNotification } from "@/lib/admin-api";
import { DetailSheet } from "../../ui/detail-sheet";
import { KeyValueList, type KeyValueItem } from "../../ui/key-value-list";
import { StatusBadge } from "../../ui/status-badge";
import {
  formatNotificationTime,
  severityLabel,
  severityTone,
} from "./notifications-model";

export interface NotificationDetailSheetProps {
  readonly notification: AdminNotification | null;
  readonly onOpenChange: (open: boolean) => void;
}

export function NotificationDetailSheet({
  notification,
  onOpenChange,
}: NotificationDetailSheetProps) {
  const metaItems: KeyValueItem[] = notification
    ? [
        { label: "通知 ID", value: notification.id, mono: true },
        {
          label: "收件人",
          value: notification.recipient_username
            ? `${notification.recipient_username} (#${notification.recipient_user_id})`
            : `#${notification.recipient_user_id}`,
          mono: true,
        },
        {
          label: "来源事件",
          value:
            notification.event_id === null || notification.event_id === undefined
              ? null
              : `#${notification.event_id}`,
          mono: true,
        },
        {
          label: "已读时间",
          value: notification.read_at
            ? formatNotificationTime(notification.read_at)
            : "未读",
        },
      ]
    : [];

  return (
    <DetailSheet
      open={notification !== null}
      onOpenChange={onOpenChange}
      title={notification?.title ?? "通知详情"}
      width="md"
    >
      {notification ? (
        <DetailSheet.Body>
          <div
            data-slot="notification-detail-badges"
            className="flex flex-wrap items-center gap-1.5"
          >
            <StatusBadge tone="neutral" title={notification.kind}>
              {notification.kind_label}
            </StatusBadge>
            <StatusBadge
              tone={severityTone(notification.severity)}
              title={`severity ${notification.severity}`}
            >
              {notification.severity_label || severityLabel(notification.severity)}
            </StatusBadge>
            <StatusBadge tone="neutral">{notification.channel}</StatusBadge>
            <span className="text-[11px] text-muted-foreground tabular-nums">
              {formatNotificationTime(notification.created_at)}
            </span>
          </div>

          {notification.body ? (
            <p
              data-slot="notification-detail-body"
              className="whitespace-pre-wrap text-sm leading-relaxed"
            >
              {notification.body}
            </p>
          ) : (
            <p
              data-slot="notification-detail-body-empty"
              className="text-sm text-muted-foreground"
            >
              无正文
            </p>
          )}

          <DetailSheet.Section title="元信息">
            <KeyValueList items={metaItems} />
          </DetailSheet.Section>

          <DetailSheet.Section title="JSON payload">
            <pre
              data-slot="notification-detail-payload"
              className="max-h-64 overflow-auto rounded-md bg-muted/50 p-2 font-mono text-[11px] leading-relaxed"
            >
              {JSON.stringify(notification.payload ?? {}, null, 2)}
            </pre>
          </DetailSheet.Section>
        </DetailSheet.Body>
      ) : null}
    </DetailSheet>
  );
}
