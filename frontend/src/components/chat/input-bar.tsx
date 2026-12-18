import { forwardRef, useCallback, useEffect, useRef, useState } from "react";
import { Loader2, Paperclip, Send, Square } from "lucide-react";

import { PendingAttachmentList } from "@/components/chat/attachments";
import { ChatCommandMenu } from "@/components/chat/chat-command-menu";
import {
  COMPOSER_ICON_BUTTON_CLASS,
  COMPOSER_OUTER_CLASS,
  COMPOSER_TEXTAREA_CLASS,
  ComposerShell,
} from "@/components/chat/composer-shell";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  matchChatCommands,
  parseChatInput,
  type ChatCommandSpec,
} from "@/lib/chat-commands";
import {
  MAX_CHAT_CHARS,
  chatLengthInfo,
  validateChatText,
} from "@/lib/chat-limits";
import type { UploadedAttachment } from "@/lib/room-types";

const MAX_CHARS = MAX_CHAT_CHARS;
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
    /**
     * agent 正在跑这一轮：
     * - 输入为空 → 发送键变成「中断本轮」，只停当前轮输出（队列保留）
     * - 输入有内容 → 发送键仍可把消息排到当前轮之后，不并发抢跑
     */
    running?: boolean;
    /** 中断请求已发出、等 listener 收尾 */
    cancelling?: boolean;
    onCancel?: () => void;
    /** 正文字符上限（code point 口径）：单聊 4000 / 群聊 2000 */
    maxChars?: number;
    value?: string;
    onValueChange?: (text: string) => void;
    attachments?: UploadedAttachment[];
    uploading?: boolean;
    uploadError?: string | null;
    onPickFiles?: (files: File[]) => void;
    onRemoveAttachment?: (storageKey: string) => void;
    /** 发一条原生指令（`/new`、`/resume`）；不传时指令按不支持处理 */
    onCommand?: (text: string) => void;
    /** 本地拦下的不支持的指令：由页面提示「不支持」，不发给服务端 */
    onUnsupported?: (name: string, reason: string) => void;
  }
>(function InputBar(
  {
    onSend,
    sending = false,
    disabled = false,
    running = false,
    cancelling = false,
    onCancel,
    maxChars = MAX_CHARS,
    value,
    onValueChange,
    attachments = [],
    uploading = false,
    uploadError = null,
    onPickFiles,
    onRemoveAttachment,
    onCommand,
    onUnsupported,
  },
  ref
) {
  const [inner, setInner] = useState("");
  const [composing, setComposing] = useState(false);
  const [menuIndex, setMenuIndex] = useState(0);
  const [menuDismissed, setMenuDismissed] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);
  const text = value === undefined ? inner : value;
  const setText = (next: string) => {
    setMenuIndex(0);
    setMenuDismissed(false);
    if (value === undefined) setInner(next);
    onValueChange?.(next);
  };
  const lengthInfo = chatLengthInfo(text, maxChars);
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
  // 空输入 + 运行中 = 停止/中断；有输入时始终是发送（排到当前轮之后）
  const stopMode = running && !canSend;
  // 只有一个词时才是指令/指令前缀；带了空格说明在填参数，菜单让位给正文
  const typingCommand = text.trimStart().startsWith("/") && !/\s/.test(text.trim());
  const menuItems = typingCommand ? matchChatCommands(text) : [];
  const menuOpen =
    menuItems.length > 0 && !menuDismissed && !disabled && !sending;
  // 本轮还在跑：`/new`、`/resume` 都会被服务端拒，菜单置灰说原因（不是藏起来）
  const commandBlockedReason = running ? "本轮回复进行中，先中断" : null;

  const runCommand = (command: ChatCommandSpec) => {
    setText(command.usage + (command.name === "resume" ? " " : ""));
    textareaRef.current?.focus();
  };

  const submit = () => {
    const trimmed = text.trim();
    // 附件上传未完成就发送会把已选文件留在清空后的输入栏里，必须等上传结束
    if ((!trimmed && attachments.length === 0) || disabled || uploading) return;
    const parsed = parseChatInput(trimmed);
    if (parsed.kind === "unknown") {
      onUnsupported?.(parsed.name, parsed.reason);
      return;
    }
    if (parsed.kind === "partial") return;
    if (parsed.kind === "command") {
      if (running) {
        setLocalError(commandBlockedReason);
        return;
      }
      if (!onCommand) {
        onUnsupported?.(parsed.name, "这里不支持指令");
        return;
      }
      onCommand(parsed.text);
      setText("");
      return;
    }
    const lengthError = validateChatText(trimmed, maxChars);
    if (lengthError) {
      setLocalError(lengthError);
      return;
    }
    setLocalError(null);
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
    <div className={`relative ${COMPOSER_OUTER_CLASS}`}>
      {menuOpen ? (
        <ChatCommandMenu
          items={menuItems}
          activeIndex={menuIndex}
          disabledReason={commandBlockedReason}
          onPick={runCommand}
        />
      ) : null}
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
          placeholder="说点什么"
          className={COMPOSER_TEXTAREA_CLASS}
          disabled={disabled}
          aria-invalid={lengthInfo.over > 0 || undefined}
          onChange={(event) => {
            setLocalError(null);
            setText(event.target.value);
          }}
          onCompositionStart={() => setComposing(true)}
          onCompositionEnd={() => setComposing(false)}
          onKeyDown={(event) => {
            if (menuOpen) {
              if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                event.preventDefault();
                const step = event.key === "ArrowDown" ? 1 : -1;
                setMenuIndex(
                  (index) =>
                    (index + step + menuItems.length) % menuItems.length
                );
                return;
              }
              if (event.key === "Escape") {
                setMenuDismissed(true);
                return;
              }
              // 前缀（`/re`）时 Enter 先补全，补全后已经是完整指令再按一次才执行
              if (event.key === "Enter" && !event.shiftKey) {
                const active = menuItems[menuIndex];
                if (active && active.usage !== text.trim().toLowerCase()) {
                  event.preventDefault();
                  runCommand(active);
                  return;
                }
              }
            }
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
          disabled={disabled || (stopMode ? cancelling : !canSend || uploading)}
          onClick={stopMode ? onCancel : submit}
          aria-label={
            stopMode ? "中断本轮" : running ? "排队发送" : "发送"
          }
        >
          {stopMode ? (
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
      <div className="mt-1 flex items-center justify-between gap-2 px-1 text-[11px] text-muted-foreground">
        <span className="min-w-0 truncate" role="status">
          {running
            ? canSend
              ? "本轮进行中 · 发送后排队"
              : "本轮进行中 · 中断保留队列"
            : ""}
        </span>
        <span
          className={
            lengthInfo.over > 0
              ? "shrink-0 tabular-nums text-destructive"
              : "shrink-0 tabular-nums"
          }
        >
          {lengthInfo.chars}/{maxChars} 字 · {lengthInfo.bytes} B
        </span>
      </div>
    </div>
  );
});
