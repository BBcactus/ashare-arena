/**
 * DM / 群聊共用的轮次块解析与渲染段（思考、工具调用、卡片、未知事件、Token 用量）。
 *
 * 两边的外壳（DM 气泡 vs 群聊带头像/作者名/引用/操作条的消息行）可以不同，
 * 但「显示什么、按什么顺序、受哪个显示开关控制」只在这里定义一份：
 * `message.meta.blocks`（后端物化的思考/卡片）与 turn 事件流回放（思考/工具/卡片/用量）
 * 合并规则一致，避免私聊和群聊各写一套逐渐漂移。
 */
import type { MessageBlock } from "@/lib/agent-types";
import type { TurnStreamState } from "@/lib/turn-events";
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

/** 正文之前：折叠思考 + 工具调用（各自读取显示开关）。 */
export function TurnLead({
  view,
  className,
}: {
  view: ResolvedTurnBlocks;
  className?: string;
}) {
  const hasThinking = Boolean(view.thinking || view.thinkingRedacted);
  if (!hasThinking && view.tools.length === 0) return null;
  return (
    <div className={className}>
      {hasThinking ? (
        <ThinkingBlock
          text={view.thinking}
          streaming={view.running}
          redacted={view.thinkingRedacted}
        />
      ) : null}
      <ToolCards tools={view.tools} />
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
