/**
 * 事件管理页（设计文档 §5.4）：`?tab=events|dlq|subscriptions`。
 *
 * - 事件：检索 + 详情抽屉 + 重放；
 * - 死信：重投 / 丢弃（填原因）；
 * - 订阅：跨 agent 反查 + 最近唤醒抽屉（只读）；
 * - 右上角「手动发事件」：表单 → 预览 JSON → 确认发布（需 `event:stream:replay`）；
 * - 写操作权限：手动发事件 / 重放事件需 `event:stream:replay`，死信重投 / 丢弃需 `event:dlq:write`；
 *   只读管理员（如 viewer / analyst）看不到这些入口（T4.2 权限 sweep）。
 *
 * 页签与各页签的筛选/分页都进 URL；`implemented` 见 routes.tsx。
 */
import * as React from "react";
import { Send } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  adminMeQueryOptions,
  publishAdminEvent,
  type AdminPublishEventInput,
  type AdminPublishEventResult,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  EVENT_TYPES,
  MANUAL_PUBLISH_SEVERITIES,
  eventTypeLabel,
} from "@/lib/event-catalog";
import { isIdentityId } from "@/lib/identity-ids";
import { SEVERITY_LABEL, labelOf } from "@/lib/labels";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { FormFields, FormSheet } from "../../ui/form-sheet";
import { Field } from "../../ui/field";
import { PageHeader } from "../../ui/page-header";
import { PageTabs, tabFromSearch } from "../../ui/page-tabs";
import { DlqTab } from "./DlqTab";
import { EventsTab } from "./EventsTab";
import { SubscriptionsTab } from "./SubscriptionsTab";

const EVENT_TABS = [
  { value: "events", label: "事件" },
  { value: "dlq", label: "死信" },
  { value: "subscriptions", label: "订阅" },
] as const;

const EVENT_TAB_VALUES: readonly string[] = EVENT_TABS.map((tab) => tab.value);

const UUID_SUBJECT_TYPES = ["agent", "principal", "user", "account"] as const;

const INITIAL_FORM = {
  type: "human.directive",
  severity: 0 as 0 | 1,
  subjectType: "agent",
  subjectId: "",
  payload: "{}",
  dedupeKey: "",
} as const;

export function parsePayloadError(payload: string): string | null {
  try {
    const parsed = JSON.parse(payload || "{}");
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      return "payload 必须是 JSON 对象";
    }
    return null;
  } catch {
    return "payload 不是合法 JSON";
  }
}

export function PublishEventSheet({
  open,
  onOpenChange,
}: {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
}) {
  const [type, setType] = React.useState<string>(INITIAL_FORM.type);
  const [severity, setSeverity] = React.useState<0 | 1>(INITIAL_FORM.severity);
  const [subjectType, setSubjectType] = React.useState<string>(INITIAL_FORM.subjectType);
  const [subjectId, setSubjectId] = React.useState<string>(INITIAL_FORM.subjectId);
  const [payload, setPayload] = React.useState<string>(INITIAL_FORM.payload);
  const [dedupeKey, setDedupeKey] = React.useState<string>(INITIAL_FORM.dedupeKey);
  const [showErrors, setShowErrors] = React.useState(false);
  const [previewOpen, setPreviewOpen] = React.useState(false);

  const resetForm = React.useCallback(() => {
    setType(INITIAL_FORM.type);
    setSeverity(INITIAL_FORM.severity);
    setSubjectType(INITIAL_FORM.subjectType);
    setSubjectId(INITIAL_FORM.subjectId);
    setPayload(INITIAL_FORM.payload);
    setDedupeKey(INITIAL_FORM.dedupeKey);
    setShowErrors(false);
    setPreviewOpen(false);
  }, []);

  const dirty =
    type !== INITIAL_FORM.type ||
    severity !== INITIAL_FORM.severity ||
    subjectType !== INITIAL_FORM.subjectType ||
    subjectId !== INITIAL_FORM.subjectId ||
    payload !== INITIAL_FORM.payload ||
    dedupeKey !== INITIAL_FORM.dedupeKey;

  const trimmedType = type.trim();
  const trimmedSubjectType = subjectType.trim();
  const trimmedSubjectId = subjectId.trim();
  const trimmedDedupeKey = dedupeKey.trim();
  const uuidSubject = (UUID_SUBJECT_TYPES as readonly string[]).includes(trimmedSubjectType);

  const payloadError = React.useMemo(() => parsePayloadError(payload), [payload]);

  const typeError = showErrors && trimmedType === "" ? "请填写事件类型" : undefined;
  const subjectTypeError =
    showErrors && trimmedSubjectType === "" ? "请填写 subject_type" : undefined;
  const subjectIdError = (() => {
    if (trimmedSubjectId === "") {
      return showErrors ? (uuidSubject ? "请填写对象 UUID" : "请填写对象 ID") : undefined;
    }
    if (uuidSubject && !isIdentityId(trimmedSubjectId)) return "请填完整的 UUID";
    return undefined;
  })();

  const ready =
    payloadError === null &&
    trimmedType !== "" &&
    trimmedSubjectType !== "" &&
    (uuidSubject ? isIdentityId(trimmedSubjectId) : trimmedSubjectId !== "");

  const parsedPayload = React.useMemo<Record<string, unknown>>(
    () => (payloadError ? {} : (JSON.parse(payload || "{}") as Record<string, unknown>)),
    [payload, payloadError],
  );

  const input: AdminPublishEventInput = {
    type: trimmedType,
    severity,
    subject_type: trimmedSubjectType,
    subject_id: trimmedSubjectId,
    payload: parsedPayload,
    dedupe_key: trimmedDedupeKey || undefined,
  };

  const publish = useAdminMutation<AdminPublishEventResult, AdminPublishEventInput>({
    mutationFn: (next) => publishAdminEvent(next),
    invalidates: () => adminInvalidationKeys("events.publish", {}),
    successToast: (_, result) =>
      `${result.created ? "已发布" : "事件已存在（dedupe_key 命中），未重复创建"} #${result.event.id}：` +
      `唤醒 ${result.woken_agents.length} 个 agent，跳过 ${result.skipped_agents.length} 个`,
    onSuccess: () => {
      resetForm();
      onOpenChange(false);
    },
  });

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      resetForm();
      publish.reset();
    }
    onOpenChange(next);
  };

  const preview = {
    type: input.type,
    severity: input.severity,
    subject: `${input.subject_type} #${input.subject_id}`,
    dedupe_key: input.dedupe_key ?? null,
    payload: input.payload,
  };

  return (
    <>
      <FormSheet
        open={open}
        onOpenChange={handleOpenChange}
        title="手动发事件"
        description="以管理员身份发布，订阅命中与预算照常生效。"
        submitLabel="预览"
        dirty={dirty}
        onSubmit={() => {
          setShowErrors(true);
          if (!ready) return;
          publish.reset();
          setPreviewOpen(true);
        }}
        isPending={publish.isPending}
      >
        <FormFields>
          <Field label="事件类型" required htmlFor="publish-event-type" error={typeError}>
            <Input
              id="publish-event-type"
              value={type}
              list="publish-event-types"
              autoComplete="off"
              spellCheck={false}
              className="font-mono text-xs md:text-xs"
              onChange={(event) => setType(event.target.value)}
            />
          </Field>
          <datalist id="publish-event-types">
            {EVENT_TYPES.map((item) => (
              <option key={item.type} value={item.type} label={item.label} />
            ))}
          </datalist>

          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="级别" required>
              <div
                role="group"
                aria-label="级别"
                className="flex h-8 items-center gap-1"
              >
                {MANUAL_PUBLISH_SEVERITIES.map((value) => (
                  <Button
                    key={value}
                    type="button"
                    size="sm"
                    variant={severity === value ? "secondary" : "outline"}
                    aria-pressed={severity === value}
                    onClick={() => setSeverity(value)}
                  >
                    {labelOf(SEVERITY_LABEL, String(value))}
                  </Button>
                ))}
              </div>
            </Field>
            <Field label="去重键 dedupe_key" htmlFor="publish-dedupe">
              <Input
                id="publish-dedupe"
                value={dedupeKey}
                placeholder="留空自动生成"
                autoComplete="off"
                spellCheck={false}
                className="h-8 font-mono text-xs md:text-xs"
                onChange={(event) => setDedupeKey(event.target.value)}
              />
            </Field>
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
            <Field
              label="subject_type"
              required
              htmlFor="publish-subject-type"
              error={subjectTypeError}
            >
              <Input
                id="publish-subject-type"
                value={subjectType}
                autoComplete="off"
                spellCheck={false}
                className="h-8 font-mono text-xs md:text-xs"
                onChange={(event) => setSubjectType(event.target.value)}
              />
            </Field>
            <Field
              label="subject_id"
              required
              htmlFor="publish-subject-id"
              error={subjectIdError}
            >
              <Input
                id="publish-subject-id"
                value={subjectId}
                placeholder={
                  uuidSubject ? "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" : "对象 ID"
                }
                autoComplete="off"
                spellCheck={false}
                className="h-8 font-mono text-xs md:text-xs"
                onChange={(event) => setSubjectId(event.target.value)}
              />
            </Field>
          </div>

          <Field label="payload" required htmlFor="publish-payload" error={payloadError}>
            <Textarea
              id="publish-payload"
              rows={6}
              spellCheck={false}
              className="font-mono text-xs md:text-xs"
              value={payload}
              onChange={(event) => setPayload(event.target.value)}
            />
          </Field>
        </FormFields>
      </FormSheet>

      <ConfirmDialog
        open={previewOpen}
        onOpenChange={(next) => {
          if (!next && publish.isPending) return;
          setPreviewOpen(next);
          if (!next) publish.reset();
        }}
        title={`确认发布 ${eventTypeLabel(input.type || "事件")}（${labelOf(SEVERITY_LABEL, String(severity))}）`}
        impact={
          <div className="space-y-2">
            <p>会立刻唤醒订阅该类型的 agent（P0 不受预算裁剪）。</p>
            <pre className="max-h-48 overflow-auto rounded-md bg-muted/60 p-2 font-mono text-[11px] leading-relaxed">
              {JSON.stringify(preview, null, 2)}
            </pre>
          </div>
        }
        confirmLabel="确认发布"
        pendingLabel="发布中…"
        cancelLabel="返回"
        isPending={publish.isPending}
        error={publish.error ? `发布失败：${adminErrorMessage(publish.error)}` : null}
        onConfirm={() => publish.mutate(input)}
      />
    </>
  );
}

export default function EventsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [publishOpen, setPublishOpen] = React.useState(false);
  const me = useQuery(adminMeQueryOptions);
  const canReplay = can(me.data ?? null, "event:stream:replay");
  const canDlqWrite = can(me.data ?? null, "event:dlq:write");

  const requestedTab = tabFromSearch(searchParams);
  const activeTab =
    requestedTab && EVENT_TAB_VALUES.includes(requestedTab) ? requestedTab : "events";

  const handleInspectSubscribers = React.useCallback(
    (eventType: string) => {
      const next = new URLSearchParams(searchParams);
      next.set("tab", "subscriptions");
      next.delete("page");
      next.set("event_type", eventType);
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  return (
    <div className="space-y-4" data-slot="events-page">
      <PageHeader
        title="事件管理"
        actions={
          canReplay ? (
            <Button type="button" size="sm" onClick={() => setPublishOpen(true)}>
              <Send className="size-3.5" aria-hidden="true" />
              手动发事件
            </Button>
          ) : undefined
        }
        tabs={<PageTabs tabs={EVENT_TABS} />}
      />

      {activeTab === "events" ? (
        <EventsTab
          onInspectSubscribers={handleInspectSubscribers}
          canReplay={canReplay}
        />
      ) : activeTab === "dlq" ? (
        <DlqTab canWrite={canDlqWrite} />
      ) : (
        <SubscriptionsTab />
      )}

      {canReplay ? (
        <PublishEventSheet open={publishOpen} onOpenChange={setPublishOpen} />
      ) : null}
    </div>
  );
}
