import { useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Markdown } from "@/components/ui/markdown";
import { CollapsibleContent } from "@/components/chat/collapsible-content";
import { parseTradeDecision, type DecisionValue, type TradeDecision } from "@/lib/trade-decision";

function DecisionFieldValue({ value, depth = 0 }: { value: DecisionValue; depth?: number }) {
  if (value === null) return <span className="text-muted-foreground">未提供</span>;
  // 深层结构保留为可换行文本，避免任意 JSON 嵌套造成递归渲染溢出。
  if (depth >= 6) return <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{JSON.stringify(value)}</p>;
  if (Array.isArray(value)) {
    return value.length ? (
      <ul className="list-disc space-y-1 pl-4">
        {value.map((entry, index) => <li key={index}><DecisionFieldValue value={entry} depth={depth + 1} /></li>)}
      </ul>
    ) : <span className="text-muted-foreground">空列表</span>;
  }
  if (typeof value === "object") {
    const entries = Object.entries(value);
    return entries.length ? (
      <dl className="space-y-2 border-l-2 pl-3">
        {entries.map(([key, entry]) => (
          <div key={key} className="min-w-0">
            <dt className="mb-0.5 text-xs text-muted-foreground [overflow-wrap:anywhere]">{key}</dt>
            <dd><DecisionFieldValue value={entry} depth={depth + 1} /></dd>
          </div>
        ))}
      </dl>
    ) : <span className="text-muted-foreground">空对象</span>;
  }
  return <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{typeof value === "boolean" ? String(value) : value === "" ? "（空）" : String(value)}</p>;
}

function TradeDecisionCard({ decision, raw }: { decision: TradeDecision; raw: string }) {
  const [showRaw, setShowRaw] = useState(false);
  return (
    <Card className="w-full min-w-0 max-w-full overflow-hidden shadow-none">
      <CardHeader className="gap-3 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="text-xs font-medium text-muted-foreground">交易决策</CardTitle>
          <CopyButton value={raw} label="复制原文" variant="ghost" className="h-6 px-1.5 text-[11px]" />
        </div>
        <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
          <p className="min-w-0 flex-1 text-base font-semibold leading-relaxed [overflow-wrap:anywhere]">{decision.direction}</p>
          <div className="min-w-0 max-w-full rounded-md bg-muted px-3 py-2 text-sm">
            <span className="mr-2 text-xs text-muted-foreground">仓位</span>
            <span className="font-medium tabular-nums [overflow-wrap:anywhere]">{decision.position}</span>
          </div>
        </div>
      </CardHeader>
      <CardContent className="space-y-3 p-4 pt-0 text-sm leading-relaxed">
        <CollapsibleContent>
          <div className="space-y-4 border-t pt-3">
            {decision.fields.map(([label, value]) => (
              <section key={label} className="min-w-0 space-y-1.5">
                <h4 className="text-xs font-medium text-muted-foreground [overflow-wrap:anywhere]">{label}</h4>
                <DecisionFieldValue value={value} />
              </section>
            ))}
          </div>
        </CollapsibleContent>
        <div className="border-t pt-2">
          <Button type="button" variant="ghost" size="sm" className="h-6 gap-1 px-1 text-xs text-muted-foreground" aria-expanded={showRaw} onClick={() => setShowRaw((current) => !current)}>
            {showRaw ? <ChevronDown /> : <ChevronRight />}原始 JSON
          </Button>
          {showRaw ? <pre className="mt-2 max-h-64 max-w-full overflow-auto whitespace-pre-wrap break-all rounded-md bg-muted p-3 text-xs">{raw}</pre> : null}
        </div>
      </CardContent>
    </Card>
  );
}

/** 单聊、群聊共用：交易决策 JSON 卡片，其余仍使用统一 Markdown。 */
export function AgentMessageContent({ content, collapse = true, fadeClassName = "from-card" }: { content: string; collapse?: boolean; fadeClassName?: string }) {
  const decision = parseTradeDecision(content);
  if (decision) return <TradeDecisionCard decision={decision} raw={content} />;
  const markdown = <Markdown className="markdown">{content}</Markdown>;
  return collapse ? <CollapsibleContent fadeClassName={fadeClassName}>{markdown}</CollapsibleContent> : markdown;
}
