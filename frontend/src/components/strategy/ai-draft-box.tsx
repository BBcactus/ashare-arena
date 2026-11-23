/**
 * AI 生成草稿：一句需求 → 后端 → 模型 → 填进当前表单。
 *
 * 只负责输入与状态；生成成功后**不落库**，用户仍要在表单里确认再保存。
 * 失败直接显示后端给的 message（未配置 / 超时 / 输出不合规都已分好码）。
 */
import { useState } from "react";
import { Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

export function AiDraftBox({
  placeholder,
  onGenerate,
}: {
  placeholder: string;
  /** 返回后端 warnings；抛错由组件显示。 */
  onGenerate: (prompt: string) => Promise<string[]>;
}) {
  const [prompt, setPrompt] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  async function run() {
    const text = prompt.trim();
    if (!text) return;
    setPending(true);
    setError(null);
    setWarnings([]);
    try {
      const next = await onGenerate(text);
      setWarnings(next);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="space-y-1.5 rounded-md border bg-muted/30 p-3">
      <div className="flex gap-2">
        <Input
          value={prompt}
          maxLength={2000}
          placeholder={placeholder}
          onChange={(event) => setPrompt(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing) {
              event.preventDefault();
              void run();
            }
          }}
        />
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="shrink-0"
          disabled={pending || !prompt.trim()}
          onClick={() => void run()}
        >
          <Sparkles className="size-4" />
          {pending ? "生成中…" : "AI 生成"}
        </Button>
      </div>
      {error ? <p className="text-xs text-destructive">{error}</p> : null}
      {warnings.length > 0 ? (
        <p className="text-xs text-muted-foreground">
          已生成，注意：{warnings.join("；")}
        </p>
      ) : null}
    </div>
  );
}
