/**
 * DM / 群聊共用的轮次块解析与渲染段（思考、工具调用、卡片、未知事件、Token 用量）。
 *
 * 两边的外壳（DM 气泡 vs 群聊带头像/作者名/引用/操作条的消息行）可以不同，
 * 但「显示什么、按什么顺序、受哪个显示开关控制」只在这里定义一份：
 * `message.meta.blocks`（后端物化的思考/卡片）与 turn 事件流回放（思考/工具/卡片/用量）
 * 合并规则一致，避免私聊和群聊各写一套逐渐漂移。
 */
import { useId, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";

import type { MessageBlock } from "@/lib/agent-types";
import type { TurnStreamState } from "@/lib/turn-events";
import { resolveProcessVisibility } from "@/lib/chat-process-collapse";
import { Button } from "@/components/ui/button";
import { useChatDisplay } from "@/components/chat/chat-display";
import {
  BlockCards,
  splitBlocks,
  ThinkingBlock,
  ToolCards,
  UnknownEventRows,
  UsageLine,
} from "@/components/chat/message-blocks";

export interface ResolvedTurnBlocks {
  thinking: string;
  thinkingRedacted: boolean;
  cards: ReturnType<typeof splitBlocks>["cards"];
  tools: TurnStreamState["tools"];
  unknown: TurnStreamState["unknown"];
  usage: TurnStreamState["usage"];
  running: boolean;
}

export function resolveTurnBlocks(
  blocks: readonly MessageBlock[] | null | undefined,
  turnState: TurnStreamState | null | undefined
): ResolvedTurnBlocks {
  const metaSplit = splitBlocks([...(blocks ?? [])]);
  const state = turnState ?? null;
  const stateSplit = state ? splitBlocks(state.blocks) : null;
  return {
    thinking:
      state?.thinking || stateSplit?.thinking || metaSplit.thinking,
    thinkingRedacted: state?.thinkingRedacted === true,
    cards:
      stateSplit && stateSplit.cards.length > 0
        ? stateSplit.cards
        : metaSplit.cards,
    tools: state?.tools ?? [],
    unknown: state?.unknown ?? [],
    usage: state?.usage ?? null,
    running:
      state?.status === "streaming" || state?.status === "cancelling",
  };
}

/**
 * 正文之前：折叠思考 + 工具调用（各自读取显示开关）。
 *
 * 开启「结束后隐藏过程」且轮次已结束（`view.running=false`，含历史消息）时，
 * 过程折叠成一个紧凑的「查看过程 / 隐藏过程」按钮：折叠态不挂载思考块与工具卡
 * （长工具列表零渲染成本），展开只作用于当前这一轮；运行中维持原样实时显示。
 * 错误/中断/无最终输出的状态与错误文案由外壳渲染，不归这里管。
 */
export function TurnLead({
  view,
  className,
}: {
  view: ResolvedTurnBlocks;
  className?: string;
}) {
  const { hideProcessOnEnd, showThinking, showTools } = useChatDisplay();
  const [expanded, setExpanded] = useState(false);
  const regionId = useId();
  const visibility = resolveProcessVisibility({
    hideProcessOnEnd,
    showThinking,
    showTools,
    running: view.running,
    thinkingText: view.thinking,
    thinkingRedacted: view.thinkingRedacted,
    toolCount: view.tools.length,
    expanded,
  });
  if (!visibility.hasProcess) return null;

  const process = (
    <>
      {visibility.showThinkingBody ? (
        <ThinkingBlock
          text={view.thinking}
          streaming={view.running}
          redacted={view.thinkingRedacted}
        />
      ) : null}
      {visibility.showToolBody ? <ToolCards tools={view.tools} /> : null}
    </>
  );

  return (
    <div className={className}>
      {visibility.collapsible ? (
        <div className="flex min-w-0 max-w-full">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 max-w-full min-w-0 gap-1 px-1.5 text-xs font-normal text-muted-foreground hover:text-foreground"
            aria-expanded={!visibility.collapsed}
            aria-controls={visibility.collapsed ? undefined : regionId}
            onClick={() => setExpanded((value) => !value)}
          >
            {visibility.collapsed ? (
              <ChevronRight className="size-3.5 shrink-0" aria-hidden="true" />
            ) : (
              <ChevronDown className="size-3.5 shrink-0" aria-hidden="true" />
            )}
            <span className="shrink-0">{visibility.toggleLabel}</span>
            {visibility.summary ? (
              <span className="min-w-0 truncate">{visibility.summary}</span>
            ) : null}
          </Button>
        </div>
      ) : null}
      {visibility.collapsed ? null : visibility.collapsible ? (
        <div id={regionId} className="flex w-full min-w-0 flex-col gap-1">
          {process}
        </div>
      ) : (
        process
      )}
    </div>
  );
}

/** 正文之后：可渲染卡片 + 未知事件 + Token 用量（各自读取显示开关）。 */
export function TurnTrail({
  view,
  className,
}: {
  view: ResolvedTurnBlocks;
  className?: string;
}) {
  if (
    view.cards.length === 0 &&
    view.unknown.length === 0 &&
    view.usage === null
  ) {
    return null;
  }
  return (
    <div className={className}>
      <BlockCards blocks={view.cards} />
      <UnknownEventRows events={view.unknown} />
      <UsageLine usage={view.usage} />
    </div>
  );
}
