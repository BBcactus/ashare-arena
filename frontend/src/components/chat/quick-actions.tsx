import { Button } from "@/components/ui/button";

/** 快捷指令：点一下填进输入栏（不直接发，用户还能改）。 */
export const QUICK_PROMPTS = [
  "现在大盘情绪怎么样？",
  "我持仓里有什么风险？",
  "自选里哪只最强，为什么？",
  "今天涨停池有主线吗？",
  "帮我写一条今日复盘笔记",
] as const;

export function QuickActions({
  onPick,
  disabled = false,
}: {
  onPick: (text: string) => void;
  disabled?: boolean;
}) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {QUICK_PROMPTS.map((prompt) => (
        <Button
          key={prompt}
          type="button"
          variant="outline"
          size="sm"
          className="h-7 rounded-full px-3 text-xs font-normal"
          disabled={disabled}
          onClick={() => onPick(prompt)}
        >
          {prompt}
        </Button>
      ))}
    </div>
  );
}
