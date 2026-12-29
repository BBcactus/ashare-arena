/**
 * 「上下文管理」页的纯逻辑（item 243 S3）：会话行的展示值、注入计数、
 * 变体徽章（含「未发送」）、空态文案、键盘导航与对比配对。
 *
 * 页面只负责渲染；**每一列显示什么、怎么截断、缺失时显示什么**都在这里，
 * 这样 `node --test` 能不依赖 DOM 钉住行为。事实来源是后端
 * `app/agent/application/context_audit.py`（`session_item` / `_variant_brief` / `prompt_context`），
 * 字段名逐字对齐，不要在这里改口径。
 */
import type {
  AdminContextPrompt,
  AdminContextSection,
  AdminContextSessionItem,
  AdminContextTurn,
  AdminContextVariantBrief,
  AdminPromptSection,
} from "./admin-api.ts";
import { formatOrigin } from "./labels.ts";
import { formatChars } from "./prompt-audit.ts";
import { formatDurationSeconds } from "./time.ts";

export { formatDurationSeconds } from "./time.ts";

/** 列表查询参数。空字符串 = 不过滤（与 `undefined` 同义）。 */
export interface ContextSessionListParams {
  /** ISO 时间（含）；`datetime-local` 的墙上时间由调用方先转 UTC。 */
  from?: string;
  to?: string;
  cli?: string;
  transport?: string;
  /** 游标 = 上一页最后一行的 `last_at|session_key`，不是页码。 */
  cursor?: string | null;
  limit?: number;
}

/**
 * 拼列表查询串。参数名以后端 `context_session_routes` 为准（`from` / `to`），
 * `limit` 永远带上——游标分页没有 `page`，别混用。
 */
export function contextSessionSearch(
  params: ContextSessionListParams = {}
): string {
  const search = new URLSearchParams();
  if (params.from) search.set("from", params.from);
  if (params.to) search.set("to", params.to);
  if (params.cli) search.set("cli", params.cli);
  if (params.transport) search.set("transport", params.transport);
  if (params.cursor) search.set("cursor", params.cursor);
  search.set("limit", String(params.limit ?? 20));
  return search.toString();
}


/** CLI 会话 id 前 8 位。尚未上报 id 的轮次显示缺省值。 */
export function sessionShortId(item: Pick<AdminContextSessionItem, "context_session_id">): string {
  return item.context_session_id?.trim().slice(0, 8) || "—";
}

/** 可复制值：没有 CLI 会话 id 的记录返回 `null`，页面据此隐藏复制按钮。 */
export function sessionCopyValue(
  item: Pick<AdminContextSessionItem, "context_session_id">
): string | null {
  return item.context_session_id?.trim() || null;
}

/**
 * 注入计数（§6.2）：只有**真正发送**的那一轮才计数。
 * `unused_full`（生成了全量但没被选中）**不进**这个式子——把它加进去会把
 * 「这一轮换了新会话」说成「注入了两次」。
 */
export function injectionLabel(
  item: Pick<AdminContextSessionItem, "full_used" | "resume_used">
): string {
  return `新会话 ${formatChars(item.full_used)} / 续用 ${formatChars(item.resume_used)}`;
}

/** 传输端口径：后端存 `acp`/`cli`，Admin 只展示实际接入方式。 */
export function transportLabel(transport: string): string {
  if (transport === "acp") return "ACP";
  if (transport === "cli") return "CLI";
  return transport || "";
}

/** 执行端展示名：DSH 用官方缩写，其余保留后端 cli 值（不猜未来 provider）。 */
export function providerLabel(cli: string): string {
  return cli === "dsh" ? "DSH" : cli || "";
}

/** 列表/详情头部的环境串：实际 transport + provider，不带版本。 */
export function environmentLabel(transport: string, cli: string): string {
  return [transportLabel(transport), providerLabel(cli)].filter(Boolean).join(" · ") || "—";
}

/** 最近一轮实际会话动作；未上报（旧记录/无回调）显示未知，不按 prompt 变体猜。 */
export function sessionActionLabel(
  action: string | null | undefined
): string {
  if (action === "new") return "新会话";
  if (action === "resumed") return "续用";
  return "未知";
}

/** 恢复能力三态只读传输层上报事实；`resume_method` 只在 supported 时展示。 */
export function resumeCapabilityLabel(
  supported: boolean | null | undefined,
  method?: string | null
): string {
  if (supported === true) {
    const value = (method ?? "").trim();
    return value ? `支持 · ${value}` : "支持";
  }
  if (supported === false) return "不支持";
  return "未知";
}

/** 原生记忆探测能力（服务端 `session_settings._capabilities().native_memory`）。 */
export interface NativeMemoryCapability {
  supported?: string | null;
  enabled?: string | null;
  reason?: string | null;
}

/** 原生记忆开关标签：只有适配器上报的 enabled/disabled 才显示确定状态。 */
export function nativeMemoryLabel(
  native: NativeMemoryCapability | null | undefined
): string {
  if (native?.enabled === "enabled") return "已启用";
  if (native?.enabled === "disabled") return "未启用";
  return "未知";
}

/** 原生记忆提示：原因 + 支持性；已启用时提示与平台记忆并存可能重复。 */
export function nativeMemoryHint(
  native: NativeMemoryCapability | null | undefined
): string {
  const support =
    native?.supported === "supported"
      ? "支持"
      : native?.supported === "unsupported"
        ? "不支持"
        : "未知";
  const parts = [`探测能力：${support}`];
  const reason = (native?.reason ?? "").trim();
  if (reason) parts.push(reason);
  if (native?.enabled === "enabled") {
    parts.push("客户端原生记忆与平台记忆是两套，内容可能重复");
  }
  return parts.join(" · ");
}

/** 截断到 `max` 个字符（含省略号）。空串给空串，调用方决定是否显示 `—`。 */
export function truncateText(
  text: string | null | undefined,
  max: number
): string {
  const value = (text ?? "").trim();
  if (!value) return "";
  if (value.length <= max) return value;
  return `${value.slice(0, Math.max(1, max - 1))}…`;
}

/** 唤醒来源徽章：按轮数倒序，同数按来源名稳定排序（不靠对象键顺序）。 */
export interface ContextOriginBadge {
  origin: string;
  label: string;
  count: number;
}

export function originSummary(
  origins: Record<string, number> | null | undefined
): ContextOriginBadge[] {
  return Object.entries(origins ?? {})
    .filter(([, count]) => Number.isFinite(count) && count > 0)
    .map(([origin, count]) => ({
      origin,
      label: formatOrigin(origin),
      count,
    }))
    .sort((left, right) =>
      right.count === left.count
        ? left.origin.localeCompare(right.origin)
        : right.count - left.count
    );
}

/**
 * 会话行的一次性展示值。页面只读这些字符串，不再各自 `??`——
 * 「缺字段显示什么」只在这里定义一次，测试也钉在这里。
 *
 * `formatTime` 由调用方注入（组件传 `formatBeijingTime(..., { date: true })`），
 * 这样本模块不依赖 `Intl` 环境，单测可以用固定格式。
 */
export interface ContextSessionRowView {
  sessionKey: string;
  sessionId: string;
  copyValue: string | null;
  range: string;
  duration: string;
  turns: string;
  injection: string;
  verdict: string;
  verdictFull: string | null;
  tokenTotal: string;
  tokenDelta: string;
  origins: ContextOriginBadge[];
  environment: string;
  environmentMuted: boolean;
  listenerVersion: string;
  /** 最近一轮实际动作（新会话/续用）；旧记录未知显示 —。 */
  lastAction: string;
  /** 传输层上报的恢复能力与方式；未知明确显示「未知」。 */
  resumeCapability: string;
}

export function contextSessionRow(
  item: AdminContextSessionItem,
  formatTime: (iso: string | null | undefined) => string
): ContextSessionRowView {
  const range =
    item.first_at && item.last_at
      ? `${formatTime(item.first_at)} → ${formatTime(item.last_at)}`
      : formatTime(item.last_at ?? item.first_at);
  const delta = item.tokens?.delta;
  return {
    sessionKey: item.session_key,
    sessionId: sessionShortId(item),
    copyValue: sessionCopyValue(item),
    range,
    duration: formatDurationSeconds(item.duration_seconds),
    turns: formatChars(item.turns),
    injection: injectionLabel(item),
    verdict:
      truncateText(item.last_verdict, 24) || "—",
    verdictFull: item.last_verdict?.trim() || null,
    tokenTotal: formatChars(item.tokens?.total),
    tokenDelta: delta == null ? "—" : `${delta > 0 ? "+" : ""}${formatChars(delta)}`,
    origins: originSummary(item.origins),
    environment:
      [
        environmentLabel(item.transport, item.cli),
        item.listener_version,
      ]
        .filter((part) => Boolean(part) && part !== "—")
        .join(" · ") || "—",
    environmentMuted: !item.reported || !item.listener_version,
    listenerVersion: item.listener_version?.trim() || "—",
    lastAction: sessionActionLabel(item.last_session_action),
    resumeCapability: resumeCapabilityLabel(
      item.resume_supported,
      item.resume_method
    ),
  };
}

export type ContextVariantTone = "full" | "resume" | "unused";

export interface ContextVariantBadge {
  label: string;
  tone: ContextVariantTone;
  /** 悬浮说明：这一条为什么在 / 不在「实际发送」里。 */
  hint: string;
}

/**
 * 变体徽章。**「未发送」是独立一档**（不是灰色全量）：备选 prompt 与发送出去的
 * prompt 混在一起，是这次要修的核心误读。
 */
export function contextVariantBadge(
  brief: Pick<
    AdminContextVariantBrief,
    "variant" | "used" | "content_chars" | "truncated"
  >
): ContextVariantBadge {
  if (!brief.used) {
    return {
      label: "未发送",
      tone: "unused",
      hint: `variant=${brief.variant}，生成了但没有发送`,
    };
  }
  if (brief.variant === "resume") {
    return { label: "续用", tone: "resume", hint: "会话续用命中，只发增量" };
  }
  return { label: "全量", tone: "full", hint: "新会话，发送全量 prompt" };
}

/** 「实际发送 / 未发送」的唯一划分口径：`sent && used` 才算发送。 */
export function partitionPrompts(prompts: AdminContextPrompt[]): {
  sent: AdminContextPrompt[];
  alternates: AdminContextPrompt[];
} {
  const sent: AdminContextPrompt[] = [];
  const alternates: AdminContextPrompt[] = [];
  for (const prompt of prompts) {
    if (prompt.sent && prompt.used) sent.push(prompt);
    else alternates.push(prompt);
  }
  return { sent, alternates };
}

export interface ContextTurnRowView {
  at: string;
  runId: string;
  origin: string;
  access: string;
  state: string;
  variant: ContextVariantBadge | null;
  tokens: string;
  tools: string;
  verdict: string;
  loadFailed: boolean;
  unusedFull: number;
  /** 本轮实际会话动作（新会话/续用）；未上报为 —。 */
  sessionAction: string;
}

/** 轮次行的一次性展示值；`used=null`（没发送）时变体徽章为 `null`。 */
export function contextTurnRow(
  turn: AdminContextTurn,
  formatTime: (iso: string | null | undefined) => string
): ContextTurnRowView {
  return {
    at: formatTime(turn.at ?? turn.started_at),
    runId: turn.run_id == null ? "—" : `#${turn.run_id}`,
    origin: formatOrigin(turn.origin),
    access: turn.access,
    state: [turn.state, turn.outcome].filter(Boolean).join(" / ") || "—",
    variant: turn.used ? contextVariantBadge(turn.used) : null,
    tokens: formatChars(turn.total_tokens),
    tools: turn.tool_calls == null ? "—" : formatChars(turn.tool_calls),
    verdict: truncateText(turn.verdict, 40) || "—",
    loadFailed: turn.load_failed,
    unusedFull: turn.unused_full,
    sessionAction: sessionActionLabel(turn.session_action),
  };
}

/**
 * static hash 变更次数（§6.3）。后端的 verdict 原文是
 * `system 段变更（old→new）`（`session_reuse.reuse_verdict`），只认这个前缀：
 * 其它原因（工作目录变、上轮没正常结束）也会换会话，但不是「静态段变了」。
 */
const STATIC_HASH_VERDICT_PREFIX = "system 段变更";

export function isStaticHashRebuild(
  verdict: string | null | undefined
): boolean {
  return (verdict ?? "").trimStart().startsWith(STATIC_HASH_VERDICT_PREFIX);
}

export function countStaticHashRebuilds(
  turns: Pick<AdminContextTurn, "verdict">[]
): number {
  return turns.reduce(
    (total, turn) => total + (isStaticHashRebuild(turn.verdict) ? 1 : 0),
    0
  );
}

/**
 * 默认对比对：**同一会话内**最近两轮有 prompt 的轮次。
 * `turns` 是最近一轮在前，所以 `left` 取较旧的那条（与 `difflib.unified_diff` 左→右一致）。
 */
export function pickAdjacentTurnPair(
  turns: Pick<AdminContextTurn, "used">[]
): { left: number; right: number } | null {
  const promptIds = turns
    .map((turn) => turn.used?.prompt_id)
    .filter((id): id is number => id != null);
  if (promptIds.length < 2) return null;
  return { left: promptIds[1], right: promptIds[0] };
}

/** 键盘上下切换：越界时停在原地（不循环），空列表给 `-1`。 */
export function nextTurnIndex(
  current: number,
  delta: number,
  length: number
): number {
  if (length <= 0) return -1;
  const base = current < 0 ? (delta > 0 ? -1 : length) : current;
  return Math.min(length - 1, Math.max(0, base + delta));
}

/**
 * 静态 system_prompt 的 11 段（顺序与后端 `prompt.PROMPT_SECTION_KEYS` 一致）。
 * **只用于展示顺序与「缺哪段」占位**；某段是不是静态以后端下发的 `section.segment`
 * 为准（后端 `context_audit.STATIC_SECTION_KEYS` 直接 import prompt 的常量）。
 * item 273 S1 把静态段从 3 段扩到 11 段，前端第二份清单漏改就会把新段误标成动态。
 */
export const STATIC_SECTION_KEYS = [
  "platform",
  "who",
  "owner",
  "competition",
  "role",
  "playbook",
  "capabilities",
  "tools",
  "subscriptions",
  "config",
  "closing",
] as const;

/** 静态段：直接按后端下发的 `segment` 过滤，不再靠前端清单判断（避免第二份清单漂移）。 */
export function staticSections(
  sections: AdminContextSection[]
): AdminContextSection[] {
  return sections.filter((section) => section.segment === "static");
}

/** 上下文分段 → `buildPromptBlocks` 能吃的分段（区间缺失的丢掉）。 */
export function toPromptSections(
  sections: AdminContextSection[]
): AdminPromptSection[] {
  return sections.flatMap((section) =>
    section.start == null || section.end == null
      ? []
      : [
          {
            key: section.key,
            title: section.title,
            source: section.source,
            segment: section.segment,
            start: section.start,
            end: section.end,
            truncated: section.truncated,
            text: section.text,
          },
        ]
  );
}

/** 分段在正文里的区间；没拉正文时后端不给区间，显示 `—`。 */
export function formatContextSectionSpan(
  section: Pick<AdminContextSection, "start" | "end">
): string {
  if (section.start == null || section.end == null) return "—";
  return `${section.start}–${section.end}`;
}

/** 工具耗时：`null` = 没配对结束事件，给 `—` 不当 0ms。 */
export function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  const minutes = Math.floor(ms / 60_000);
  return `${minutes}m${Math.round((ms % 60_000) / 1000)}s`;
}

/** 工具结果一句话：状态 + 字数；有调用没结果时明说「未上报」。 */
export function toolResultLabel(
  result:
    | { status: string; chars: number; unreported: boolean }
    | null
    | undefined
): string {
  if (!result) return "无结果事件";
  if (result.unreported) return "结果未上报";
  return `${result.status || "—"} · ${formatChars(result.chars)} 字`;
}

/** 工具入参 JSON 化；`undefined`/`null` 给空串，调用方决定显示什么。 */
export function formatToolInput(input: unknown): string {
  if (input == null) return "";
  if (typeof input === "string") return input;
  try {
    return JSON.stringify(input, null, 2);
  } catch {
    return String(input);
  }
}

/** 事件 kind（`context_audit.EVENT_KINDS`）的中文名；未知值原样。 */
export const EVENT_KIND_LABEL: Record<string, string> = {
  delta: "增量",
  text: "文本",
  thinking: "思考",
  tool_call: "工具调用",
  tool_result: "工具结果",
  usage: "用量",
  block: "块",
  progress: "进度",
  done: "结束",
  error: "错误",
  reset: "重置",
};

export function eventKindLabel(kind: string | null | undefined): string {
  const value = (kind ?? "").trim();
  if (!value) return "—";
  return EVENT_KIND_LABEL[value] ?? value;
}

export type ContextEmptyKind =
  | "permission"
  | "error"
  | "no-record"
  | "old-listener"
  | "filtered";

export interface ContextEmptyState {
  title: string;
  hint?: string;
}

/**
 * 空态（§6.2）：没跑过 / 老 listener 没上报 / 筛选无结果 / 已下线的老分组。
 *
 * 标题必须两两不同——每种空态的下一步不一样（等 agent 跑、升级 listener、
 * 换筛选、回列表），混成一个「暂无数据」等于没说。
 */
export function contextEmptyState(
  kind: ContextEmptyKind,
  detail?: string | null
): ContextEmptyState {
  switch (kind) {
    case "permission":
      return {
        title: "没有查看上下文的权限",
        hint: "需要 agent:prompt:read，请联系超级管理员分配。",
      };
    case "error":
      return { title: "上下文记录加载失败", hint: detail?.trim() || undefined };
    case "filtered":
      return {
        title: "没有符合条件的会话",
        hint: "换个时间范围 / CLI / 端口，或清空筛选。",
      };
    case "old-listener":
      return {
        title: "listener 还不上报上下文",
        hint: detail?.trim()
          ? `listener ${detail.trim()} 没有 prompt_audit 能力位，升级后新记录才按会话出现。`
          : "需要 prompt_audit 能力位，升级 listener 后新记录才按会话出现。",
      };
    default:
      return {
        title: "还没有上下文记录",
        hint: "agent 跑过一轮后，这里按 CLI 会话列出每轮的注入与工具调用。",
      };
  }
}
