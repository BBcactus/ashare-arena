import { useEffect, useMemo, useRef, useState } from "react";
import { AtSign, Loader2, MessageSquareQuote, Paperclip, Send, Square, X } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { Textarea } from "@/components/ui/textarea";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { PendingAttachmentList } from "@/components/chat/attachments";
import {
  COMPOSER_ICON_BUTTON_CLASS,
  COMPOSER_OUTER_CLASS,
  COMPOSER_TEXTAREA_CLASS,
  ComposerShell,
} from "@/components/chat/composer-shell";
import {
  MAX_ROOM_CHARS,
  chatLengthInfo,
  validateChatText,
} from "@/lib/chat-limits";
import type { RoomMember, UploadedAttachment } from "@/lib/room-types";
import { engineLabel } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

export interface ReplyTarget {
  id: number;
  senderName: string;
  content: string;
}

export interface RoomComposerProps {
  value: string;
  onValueChange: (value: string) => void;
  members: RoomMember[];
  replyTo: ReplyTarget | null;
  onCancelReply: () => void;
  onSend: () => void;
  sending?: boolean;
  disabled?: boolean;
  /** 群里有轮次正在跑：空输入时发送键变中断，有输入时可排队发送 */
  running?: boolean;
  cancelling?: boolean;
  onCancel?: () => void;
  /** 群聊正文上限（code point 口径，服务端 2000） */
  maxChars?: number;
  /** 已上传待发送的附件 */
  attachments?: UploadedAttachment[];
  /** 正在上传（按钮转圈，发送暂不可用） */
  uploading?: boolean;
  onPickFiles?: (files: FileList) => void;
  onRemoveAttachment?: (storageKey: string) => void;
  /** 发送失败时贴在输入栏上方的错误 */
  error?: string | null;
}

const MENTION_RE = /(^|\s)@([^\s@]*)$/;

/** 群聊输入栏（`docs/chat-ui.md` §3.3）：引用条 + `@` 选择器 + 附件 + 发送。 */
export function RoomComposer({
  value,
  onValueChange,
  members,
  replyTo,
  onCancelReply,
  onSend,
  sending = false,
  disabled = false,
  running = false,
  cancelling = false,
  onCancel,
  maxChars = MAX_ROOM_CHARS,
  error = null,
  attachments = [],
  uploading = false,
  onPickFiles,
  onRemoveAttachment,
}: RoomComposerProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const [mentionOpen, setMentionOpen] = useState(false);
  const [mentionQuery, setMentionQuery] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);
  const lengthInfo = chatLengthInfo(value, maxChars);
  const canSend = value.trim() !== "" || attachments.length > 0;
  const stopMode = running && !canSend;

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  }, [value]);

  useEffect(() => {
    if (replyTo) textareaRef.current?.focus();
  }, [replyTo]);

  const filtered = useMemo(() => {
    const query = mentionQuery.toLowerCase();
    const list = members.filter((m) => (m.name ?? "").toLowerCase().includes(query));
    return list;
  }, [members, mentionQuery]);

  const syncMention = (text: string, caret: number) => {
    const before = text.slice(0, caret);
    const match = before.match(MENTION_RE);
    if (!match) {
      setMentionOpen(false);
      return;
    }
    setMentionQuery(match[2] ?? "");
    setMentionOpen(true);
  };

  const handleChange = (event: React.ChangeEvent<HTMLTextAreaElement>) => {
    const next = event.target.value;
    setLocalError(null);
    onValueChange(next);
    syncMention(next, event.target.selectionStart ?? next.length);
  };

  const insertMention = (label: string) => {
    const el = textareaRef.current;
    const caret = el?.selectionStart ?? value.length;
    const before = value.slice(0, caret);
    const match = before.match(MENTION_RE);
    const start = match ? before.length - (match[2]?.length ?? 0) - 1 : caret;
    const next = `${value.slice(0, start)}@${label} ${value.slice(caret)}`;
    onValueChange(next);
    setMentionOpen(false);
    const pos = start + label.length + 2;
    window.requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(pos, pos);
    });
  };

  const submit = () => {
    if (disabled || uploading || stopMode) return;
    const trimmed = value.trim();
    if (!trimmed && attachments.length === 0) return;
    const lengthError = validateChatText(trimmed, maxChars);
    if (lengthError) {
      setLocalError(lengthError);
      return;
    }
    setLocalError(null);
    onSend();
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (mentionOpen && (event.key === "Escape" || event.key === "ArrowDown")) {
      setMentionOpen(false);
      return;
    }
    if (event.key === "Enter" && !event.shiftKey) {
      if (event.nativeEvent.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      submit();
    }
  };

  const displayError = localError ?? error;

  return (
    <div className={COMPOSER_OUTER_CLASS}>
      {replyTo ? (
        <div className="mb-2 flex items-start gap-2 rounded-md border-l-2 border-primary/50 bg-muted/50 px-2 py-1.5">
          <MessageSquareQuote className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
          <div className="min-w-0 flex-1">
            <div className="text-[11px] font-medium text-muted-foreground">
              回复 {replyTo.senderName}
            </div>
            <div className="truncate text-xs text-muted-foreground/90">{replyTo.content}</div>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-6"
            aria-label="取消引用"
            onClick={onCancelReply}
          >
            <X className="size-3.5" />
          </Button>
        </div>
      ) : null}

      <PendingAttachmentList
        items={attachments}
        uploading={uploading}
        onRemove={(key) => onRemoveAttachment?.(key)}
      />

      {displayError ? <p className="mb-1 text-xs text-destructive">{displayError}</p> : null}

      <Popover open={mentionOpen} onOpenChange={setMentionOpen}>
        <PopoverAnchor asChild>
          <ComposerShell>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className={COMPOSER_ICON_BUTTON_CLASS}
                  aria-label="提及某人"
                  disabled={disabled}
                  onClick={() => {
                    const el = textareaRef.current;
                    const caret = el?.selectionStart ?? value.length;
                    onValueChange(`${value.slice(0, caret)}@${value.slice(caret)}`);
                    setMentionQuery("");
                    setMentionOpen(true);
                    window.requestAnimationFrame(() => {
                      el?.focus();
                      el?.setSelectionRange(caret + 1, caret + 1);
                    });
                  }}
                >
                  <AtSign className="size-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>提及</TooltipContent>
            </Tooltip>

            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className={COMPOSER_ICON_BUTTON_CLASS}
                  aria-label="添加附件"
                  disabled={disabled || uploading}
                  onClick={() => fileRef.current?.click()}
                >
                  <Paperclip className="size-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>附件 · 单个 ≤10MB</TooltipContent>
            </Tooltip>

            <input
              ref={fileRef}
              type="file"
              multiple
              hidden
              onChange={(event) => {
                if (event.target.files?.length) onPickFiles?.(event.target.files);
                event.target.value = "";
              }}
            />

            <Textarea
              ref={textareaRef}
              rows={1}
              value={value}
              disabled={disabled}
              placeholder="说点什么"
              className={COMPOSER_TEXTAREA_CLASS}
              aria-invalid={lengthInfo.over > 0 || undefined}
              onChange={handleChange}
              onKeyDown={handleKeyDown}
              onClick={(event) =>
                syncMention(value, event.currentTarget.selectionStart ?? value.length)
              }
            />

            <Button
              type="button"
              size="icon"
              className={COMPOSER_ICON_BUTTON_CLASS}
              aria-label={stopMode ? "中断本轮" : running ? "排队发送" : "发送"}
              disabled={
                disabled ||
                (stopMode
                  ? cancelling
                  : uploading || !canSend)
              }
              onClick={stopMode ? onCancel : submit}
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
        </PopoverAnchor>

        <PopoverContent
          side="top"
          align="start"
          className="w-64 p-0"
          onOpenAutoFocus={(event) => event.preventDefault()}
        >
          <Command shouldFilter={false}>
            <CommandList>
              <CommandGroup heading="提醒谁">
                <CommandItem
                  value="all"
                  onSelect={() => insertMention("all")}
                  className="gap-2"
                >
                  <Badge variant="secondary" className="text-[10px]">
                    @all
                  </Badge>
                  全房都看
                </CommandItem>
                {filtered.map((member) => (
                  <CommandItem
                    key={member.agent_id}
                    value={`${member.agent_id}`}
                    onSelect={() => insertMention(member.name)}
                    className="gap-2"
                  >
                    <span
                      className={cn(
                        "size-1.5 rounded-full",
                        member.online ? "bg-emerald-500" : "bg-muted-foreground/40",
                      )}
                    />
                    <span className="min-w-0 flex-1 truncate">{member.name}</span>
                    <span className="text-[10px] text-muted-foreground">
                      {engineLabel(member.engine)}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
              {filtered.length === 0 ? (
                <CommandEmpty>没有匹配的成员</CommandEmpty>
              ) : null}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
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
}
