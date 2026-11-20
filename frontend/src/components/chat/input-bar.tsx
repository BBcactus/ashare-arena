import { forwardRef, useState } from "react";
import { Loader2, Send } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";

const MAX_CHARS = 4000;

/**
 * 输入栏：Enter 发送 / Shift+Enter 换行，中文输入法组字期间不误发。
 */
export const InputBar = forwardRef<
  HTMLTextAreaElement,
  {
    onSend: (text: string) => void;
    sending?: boolean;
    disabled?: boolean;
    value?: string;
    onValueChange?: (text: string) => void;
  }
>(function InputBar(
  { onSend, sending = false, disabled = false, value, onValueChange },
  ref
) {
  const [inner, setInner] = useState("");
  const [composing, setComposing] = useState(false);
  const text = value === undefined ? inner : value;
  const setText = (next: string) => {
    if (value === undefined) setInner(next);
    onValueChange?.(next);
  };

  const submit = () => {
    const trimmed = text.trim();
    if (!trimmed || sending || disabled) return;
    onSend(trimmed);
    setText("");
  };

  return (
    <div className="border-t bg-card/40 p-3">
      <div className="flex items-end gap-2">
        <Textarea
          ref={ref}
          value={text}
          rows={2}
          maxLength={MAX_CHARS}
          placeholder="说点什么，Enter 发送 · Shift+Enter 换行"
          className="max-h-40 min-h-[52px] resize-none"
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
          className="size-[52px] shrink-0"
          disabled={sending || disabled || text.trim() === ""}
          onClick={submit}
          aria-label="发送"
        >
          {sending ? (
            <Loader2 className="size-4 animate-spin" />
          ) : (
            <Send className="size-4" />
          )}
        </Button>
      </div>
      <div className="mt-1 flex items-center justify-between text-[11px] text-muted-foreground">
        <span>指令以 owner 权限唤醒 agent；平台事件唤醒的 session 不可下单。</span>
        <span>
          {text.length}/{MAX_CHARS}
        </span>
      </div>
    </div>
  );
});
