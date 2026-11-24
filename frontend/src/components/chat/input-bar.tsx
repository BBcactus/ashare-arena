import { forwardRef, useCallback, useEffect, useRef, useState } from "react";
import { Loader2, Paperclip, Send, Square } from "lucide-react";

import { PendingAttachmentList } from "@/components/chat/attachments";
import {
  COMPOSER_ICON_BUTTON_CLASS,
  COMPOSER_OUTER_CLASS,
  COMPOSER_TEXTAREA_CLASS,
  ComposerShell,
} from "@/components/chat/composer-shell";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { UploadedAttachment } from "@/lib/room-types";

const MAX_CHARS = 4000;
/** 与群聊 composer 一致：超过这个高度就内部滚动，别把正文顶到看不见 */
const MAX_TEXTAREA_HEIGHT = 180;
/** 与后端 `MAX_ATTACHMENTS_PER_MESSAGE` / `ATTACHMENT_MIME_ALLOWLIST` / `MAX_ATTACHMENT_BYTES` 对齐 */
const MAX_ATTACHMENTS = 8;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
const ALLOWED_MIME = [
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "application/pdf",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "text/csv",
  "text/plain",
  "text/markdown",
  "application/json",
];

/**
 * 输入栏：Enter 发送 / Shift+Enter 换行，中文输入法组字期间不误发。
 * 只发附件时不要求正文（服务端落 `[附件]` 占位）。
 */
export const InputBar = forwardRef<
  HTMLTextAreaElement,
  {
    onSend: (text: string, attachments: UploadedAttachment[]) => void;
    sending?: boolean;
    disabled?: boolean;
    /** agent 正在跑这一轮：发送键切换成「中断」，同时禁止再发一条 */
    running?: boolean;
    /** 中断请求已发出、等 listener 收尾 */
    cancelling?: boolean;
    onCancel?: () => void;
    value?: string;
    onValueChange?: (text: string) => void;
    attachments?: UploadedAttachment[];
    uploading?: boolean;
    uploadError?: string | null;
    onPickFiles?: (files: File[]) => void;
    onRemoveAttachment?: (storageKey: string) => void;
  }
>(function InputBar(
  {
    onSend,
    sending = false,
    disabled = false,
    running = false,
    cancelling = false,
    onCancel,
    value,
    onValueChange,
    attachments = [],
    uploading = false,
    uploadError = null,
    onPickFiles,
    onRemoveAttachment,
  },
  ref
) {
  const [inner, setInner] = useState("");
  const [composing, setComposing] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);
  const text = value === undefined ? inner : value;
  const setText = (next: string) => {
    if (value === undefined) setInner(next);
    onValueChange?.(next);
  };
  // 高度跟着内容走：父级把 ref 拿去聚焦，所以既要转发又要留一份自己量高度
  const setTextareaRef = useCallback(
    (node: HTMLTextAreaElement | null) => {
      textareaRef.current = node;
      if (typeof ref === "function") ref(node);
      else if (ref) {
        (ref as React.MutableRefObject<HTMLTextAreaElement | null>).current = node;
      }
    },
    [ref]
  );
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, MAX_TEXTAREA_HEIGHT)}px`;
  }, [text]);
  const canSend = text.trim() !== "" || attachments.length > 0;

  const submit = () => {
    const trimmed = text.trim();
    if ((!trimmed && attachments.length === 0) || sending || running || disabled)
      return;
    onSend(trimmed, attachments);
    setText("");
  };

  const pick = (files: FileList | null) => {
    if (!files?.length || !onPickFiles) return;
    setLocalError(null);
    const picked = Array.from(files);
    if (attachments.length + picked.length > MAX_ATTACHMENTS) {
      setLocalError(`一条消息最多 ${MAX_ATTACHMENTS} 个附件`);
      return;
    }
    const oversized = picked.find((file) => file.size > MAX_ATTACHMENT_BYTES);
    if (oversized) {
      setLocalError(`${oversized.name} 超过 10MB`);
      return;
    }
    const denied = picked.find(
      (file) => file.type && !ALLOWED_MIME.includes(file.type)
    );
    if (denied) {
      setLocalError(`不支持的文件类型：${denied.type}`);
      return;
    }
    onPickFiles(picked);
  };

  return (
    <div className={COMPOSER_OUTER_CLASS}>
      {attachments.length || uploading ? (
        <div className="mb-2">
          <PendingAttachmentList
            items={attachments}
            uploading={uploading}
            onRemove={(key) => onRemoveAttachment?.(key)}
          />
        </div>
      ) : null}
      {localError || uploadError ? (
        <p className="mb-1 px-1 text-[11px] text-destructive">
          {localError ?? uploadError}
        </p>
      ) : null}
      <ComposerShell>
        {onPickFiles ? (
          <>
            <input
              ref={fileRef}
              type="file"
              multiple
              className="hidden"
              aria-label="选择附件"
              onChange={(event) => {
                pick(event.target.files);
                event.target.value = "";
              }}
            />
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className={COMPOSER_ICON_BUTTON_CLASS}
              disabled={disabled || uploading}
              aria-label="添加附件"
              onClick={() => fileRef.current?.click()}
            >
              {uploading ? (
                <Loader2 className="size-4 animate-spin" />
              ) : (
                <Paperclip className="size-4" />
              )}
            </Button>
          </>
        ) : null}
        <Textarea
          ref={setTextareaRef}
          value={text}
          rows={1}
          maxLength={MAX_CHARS}
          placeholder="说点什么"
          className={COMPOSER_TEXTAREA_CLASS}
          disabled={disabled}
          onChange={(event) => setText(event.target.value)}
          onCompositionStart={() => setComposing(true)}
          onCompositionEnd={() => setComposing(false)}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.shiftKey) return;
            // 中文输入法选词时的 Enter 不发送
            if (composing || event.nativeEvent.isComposing) return;
            event.preventDefault();
            submit();
          }}
        />
        <Button
          type="button"
          size="icon"
          className={COMPOSER_ICON_BUTTON_CLASS}
          disabled={running ? cancelling : sending || disabled || !canSend}
          onClick={running ? onCancel : submit}
          aria-label={running ? "中断" : "发送"}
        >
          {running ? (
            cancelling ? (
              <Loader2 className="size-4 animate-spin" />
            ) : (
              <Square className="size-4 fill-current" />
            )
          ) : sending ? (
            <Loader2 className="size-4 animate-spin" />
          ) : (
            <Send className="size-4" />
          )}
        </Button>
      </ComposerShell>
      <div className="mt-1 flex items-center justify-end px-1 text-[11px] text-muted-foreground">
        <span>
          {text.length}/{MAX_CHARS}
        </span>
      </div>
    </div>
  );
});
