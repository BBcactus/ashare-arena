/**
 * Prompt 审计页的纯逻辑：过滤参数、分段块、diff 选择与结论、空态文案。
 *
 * 页面只负责渲染，所有「按什么算」都在这里，这样 `node --test` 能不依赖 DOM 钉住行为。
 * 契约来源：`docs/prompt-management.md` §8（列表列 / 会话事实）、§9（读侧 API）、
 * §10（分段视图与三态）。字段名与 §9.2 逐字对齐，不要在这里改口径。
 */
import type {
  AdminPromptDiff,
  AdminPromptRun,
  AdminPromptSection,
  AdminPromptSession,
} from "./admin-api.ts";

/** 列表查询参数。空字符串 = 不过滤（`""` 和 `undefined` 一个意思）。 */
export interface AdminPromptListParams {
  page?: number;
  page_size?: number;
  origin?: string;
  variant?: string;
  session_id?: string;
  run_id?: number;
  /** ISO 时间（含）；`datetime-local` 的墙上时间由调用方先转 UTC。 */
  from?: string;
  to?: string;
}

/**
 * 拼列表查询串。参数名以 §9.2 为准（`from` / `to` 不是 `from_` / `to_`），
 * 分页永远带上——后端按统一分页内核返回 `pagination`。
 */
export function promptListSearch(params: AdminPromptListParams = {}): string {
  const search = new URLSearchParams();
  if (params.origin) search.set("origin", params.origin);
  if (params.variant) search.set("variant", params.variant);
  if (params.session_id) search.set("session_id", params.session_id);
  if (params.run_id != null) search.set("run_id", String(params.run_id));
  if (params.from) search.set("from", params.from);
  if (params.to) search.set("to", params.to);
  search.set("page", String(params.page ?? 1));
  search.set("page_size", String(params.page_size ?? 20));
  return search.toString();
}

export type PromptVariantTone = "full" | "resume" | "rotated" | "fallback";

export interface PromptVariantBadge {
  label: string;
  tone: PromptVariantTone;
}

/**
 * 变体徽章（§8.3）。轮换和退回都落在「全量」这一支，但语义不同：
 * 轮换 = 全量 + 交接摘要，退回 = 想续用但没接上，必须一眼分开。
 */
export function promptVariantBadge(
  row: Pick<AdminPromptRun, "variant" | "rotated" | "fallback">
): PromptVariantBadge {
  if (row.rotated) return { label: "轮换", tone: "rotated" };
  if (row.fallback) return { label: "全量(退回)", tone: "fallback" };
  return row.variant === "resume"
    ? { label: "续用", tone: "resume" }
    : { label: "全量", tone: "full" };
}

export type PromptSystemChannelTone = "inline" | "system";

export interface PromptSystemChannelBadge {
  label: string;
  tone: PromptSystemChannelTone;
  /** 悬浮说明：这一轮的静态段（你是谁 / 工具 / 收尾）到底进了哪个通道。 */
  hint: string;
}

const SYSTEM_CHANNEL_LABEL: Record<string, { label: string; hint: string }> = {
  inline: { label: "inline", hint: "静态段仍在用户消息里（等价旧行为）" },
  cli_flag: { label: "CLI flag", hint: "--append-system-prompt" },
  acp_session_new: { label: "ACP 新建", hint: "session/new 带 systemPrompt" },
  reused: { label: "沿用", hint: "会话里已有 system 段，本轮未注入" },
};

/**
 * 通道徽章（item 227）。`null` = 老 listener 没上报，**不要**画成 `inline`：
 * 「没记录」和「退回用户消息」是两件事，画错会让人以为分层没生效。
 */
export function promptSystemChannelBadge(
  row: Pick<AdminPromptRun, "system_channel" | "system_chars">
): PromptSystemChannelBadge | null {
  const channel = row.system_channel;
  if (channel == null) return null;
  const known = SYSTEM_CHANNEL_LABEL[channel] ?? { label: String(channel), hint: "" };
  const size =
    channel === "inline" || channel === "reused"
      ? ""
      : row.system_chars != null
        ? ` · ${formatChars(row.system_chars)} 字`
        : "";
  return {
    label: known.label,
    tone: channel === "inline" ? "inline" : "system",
    hint: `${known.hint}${size}`,
  };
}

/** 千分位。不用 `toLocaleString`（lint-time-usage 禁），也避免不同环境分组符不一致。 */export function formatChars(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return String(Math.trunc(value)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** 段字数占比，一位小数；总量为 0 时给 `—`，不编 0.0%。 */
export function formatSectionShare(chars: number, total: number): string {
  if (!total || total <= 0 || !Number.isFinite(chars)) return "—";
  return `${((chars / total) * 100).toFixed(1)}%`;
}

/** 段在正文里的区间，展示成半开区间 `[start, end)` 的 `start–end`。 */
export function formatSectionSpan(section: Pick<AdminPromptSection, "start" | "end">): string {
  return `${section.start}–${section.end}`;
}

/** 端口 + 客户端 + listener 版本，拼不出任何一项就给 `—`。 */
export function promptTransportLabel(
  row: Pick<AdminPromptRun, "transport" | "cli" | "listener_version">
): string {
  const parts = [
    row.transport === "acp" ? "ACP" : row.transport === "cli" ? "CLI" : row.transport,
    row.cli,
    row.listener_version,
  ].filter((part): part is string => Boolean(part));
  return parts.length ? parts.join(" · ") : "—";
}

/** session 前缀：空 = 新会话（§8.3 明写，不能显示成空白）。 */
export function promptSessionPrefix(prefix: string | null | undefined): string {
  return prefix?.trim() ? prefix.trim() : "新会话";
}

/** 复用判定的可读结论；`verdict` 是 listener 给的原文，没有才回落布尔。 */
export function promptReuseLabel(
  session: Pick<AdminPromptSession, "reuse_hit" | "verdict">
): string {
  if (session.verdict?.trim()) return session.verdict.trim();
  return session.reuse_hit ? "命中复用" : "未命中，新开会话";
}

/**
 * 块在正文里的归属：`static` = system_prompt 静态段，`dynamic` = 用户 prompt 动态段，
 * 空串 = 分不出来（退化分块 / 段间无归属 gap / 正文尾部）。
 * 只用于渲染分组，不参与区间计算。
 */
export type PromptBlockSegment = "static" | "dynamic" | "";

export interface PromptBlock {
  key: string;
  title: string;
  source: string;
  segment: PromptBlockSegment;
  start: number;
  end: number;
  text: string;
}

/** 段 → 块的 key。分段表点行高亮正文块时两边必须用同一个算法。 */
export function promptSectionBlockKey(
  section: Pick<AdminPromptSection, "key" | "start">
): string {
  return `${section.key}-${section.start}`;
}

export interface PromptBlocksResult {
  blocks: PromptBlock[];
  /** 是否按 section 切块。false = 分段缺失或区间非法，已退化成按段落切块。 */
  sectioned: boolean;
}

const GAP_TITLE = "（无归属）";
const CHUNK_CHARS = 2000;

/**
 * 分段区间是否可用：有序、不重叠、落在正文内。
 * 任何一条不满足就整份退化成段落切块——宁可少高亮，不能错位高亮。
 */
function sectionsUsable(content: string, sections: AdminPromptSection[]): boolean {
  if (!sections.length) return false;
  let cursor = 0;
  for (const section of sections) {
    if (!Number.isInteger(section.start) || !Number.isInteger(section.end)) return false;
    if (section.start < cursor || section.end <= section.start) return false;
    if (section.end > content.length) return false;
    cursor = section.end;
  }
  return true;
}

/**
 * 把正文切成可折叠的块。有合法 section 时一块 = 一段（DOM 节点数与段数同级，
 * 几十 KB 的正文也就十来个节点）；没有 section 时按段落聚合，单块不超过 `CHUNK_CHARS`。
 */
export function buildPromptBlocks(
  content: string,
  sections: AdminPromptSection[]
): PromptBlocksResult {
  if (!sectionsUsable(content, sections)) {
    return {
      blocks: chunkPromptText(content).map((chunk, index) => ({
        key: `chunk-${index}`,
        title: `第 ${index + 1} 块`,
        source: "",
        segment: "",
        ...chunk,
      })),
      sectioned: false,
    };
  }

  const blocks: PromptBlock[] = [];
  let cursor = 0;
  for (const section of sections) {
    if (section.start > cursor) {
      const gap = content.slice(cursor, section.start);
      // 段间通常只是 `\n\n`，空白不单独成块，否则点「段」会高亮到看不见的东西。
      if (gap.trim()) {
        blocks.push({
          key: `gap-${section.key}-${cursor}`,
          title: GAP_TITLE,
          source: "",
          segment: "",
          start: cursor,
          end: section.start,
          text: gap,
        });
      }
    }
    blocks.push({
      key: promptSectionBlockKey(section),
      title: section.title || section.key,
      source: section.source,
      // 段对象带 `segment` 时透传，让页面能按静态/动态分组；没带就退化成空串。
      segment: section.segment ?? "",
      start: section.start,
      end: section.end,
      // 详情接口给了段文本就用它，省得前端再切一次；列表行没有正文，切出来是空。
      text: section.text ?? content.slice(section.start, section.end),
    });
    cursor = section.end;
  }
  const tail = content.slice(cursor);
  if (tail.trim()) {
    blocks.push({
      key: `tail-${cursor}`,
      title: GAP_TITLE,
      source: "",
      segment: "",
      start: cursor,
      end: content.length,
      text: tail,
    });
  }
  return { blocks, sectioned: true };
}

/** 无分段时的兜底：按空行聚合，超长段落硬切。返回的区间可直接用于高亮。 */
export function chunkPromptText(
  content: string,
  maxChars = CHUNK_CHARS
): { start: number; end: number; text: string }[] {
  const chunks: { start: number; end: number; text: string }[] = [];
  if (!content) return chunks;

  const paragraphs: { start: number; end: number }[] = [];
  const separator = /\n{2,}/g;
  let cursor = 0;
  let match: RegExpExecArray | null;
  while ((match = separator.exec(content)) !== null) {
    paragraphs.push({ start: cursor, end: match.index });
    cursor = match.index + match[0].length;
  }
  paragraphs.push({ start: cursor, end: content.length });

  let blockStart: number | null = null;
  let blockEnd = 0;
  const flush = () => {
    if (blockStart == null) return;
    const text = content.slice(blockStart, blockEnd);
    if (text.trim()) chunks.push({ start: blockStart, end: blockEnd, text });
    blockStart = null;
  };

  for (const paragraph of paragraphs) {
    if (paragraph.end <= paragraph.start) continue;
    const paragraphChars = paragraph.end - paragraph.start;
    if (paragraphChars > maxChars) {
      flush();
      for (let offset = paragraph.start; offset < paragraph.end; offset += maxChars) {
        const end = Math.min(offset + maxChars, paragraph.end);
        chunks.push({ start: offset, end, text: content.slice(offset, end) });
      }
      continue;
    }
    if (blockStart == null) blockStart = paragraph.start;
    blockEnd = paragraph.end;
    if (blockEnd - blockStart >= maxChars) flush();
  }
  flush();
  return chunks;
}

/**
 * 默认 diff 对：同一 agent 的相邻两轮（列表按 `ingested_at DESC` 返回）。
 * `left` 是较早那轮，`right` 是较新那轮——和 `difflib.unified_diff` 的左→右一致。
 */
export function pickAdjacentPromptPair(
  rows: Pick<AdminPromptRun, "id">[]
): { left: number; right: number } | null {
  if (rows.length < 2) return null;
  return { left: rows[1].id, right: rows[0].id };
}

/**
 * 入口与请求都要按这个权限点收口（§9.1）。`*` 是超级管理员的通配。
 * 没有权限时页面给明确提示，不是 403 白屏。
 */
export function canReadPrompts(
  permissions: string[] | null | undefined,
  superAdmin = false
): boolean {
  if (superAdmin) return true;
  if (!permissions) return false;
  return permissions.includes("*") || permissions.includes("agent:prompt:read");
}

export type PromptEmptyKind =
  | "permission"
  | "error"
  | "no-record"
  | "old-listener"
  | "filtered";

export interface PromptEmptyState {
  title: string;
  hint?: string;
}

/**
 * 空态文案（§10 / §6.5）。「没有记录」有两种原因，靠列表接口的 `listener.can_report_prompts`
 * 区分：老 listener 没有 `prompt_audit` 能力位 → `old-listener`；有上报能力却没行 →
 * `no-record`（可能是上报失败）。两种情况标题都用同一句「本轮无 prompt 记录」，
 * 只有小字不同——用户要的是「这轮没东西看」，不是能力位说明。
 */
export function promptEmptyState(
  kind: PromptEmptyKind,
  detail?: string | null
): PromptEmptyState {
  switch (kind) {
    case "permission":
      return {
        title: "没有查看 Prompt 记录的权限",
        hint: "需要 agent:prompt:read，请联系超级管理员分配。",
      };
    case "error":
      return { title: "Prompt 记录加载失败", hint: detail?.trim() || undefined };
    case "filtered":
      return { title: "没有符合条件的轮次", hint: "换个 origin / variant，或清空时间范围。" };
    case "old-listener":
      return {
        title: "本轮无 prompt 记录",
        hint: detail?.trim()
          ? `listener ${detail.trim()} 还不上报 Prompt（需要 prompt_audit 能力位）。`
          : "listener 还不上报 Prompt（需要 prompt_audit 能力位）。",
      };
    default:
      return {
        title: "本轮无 prompt 记录",
        hint: "listener 有上报能力，但这一轮没有快照（可能上报失败）。",
      };
  }
}

/** unified diff 每一行的着色类别；`---` / `+++` / `@@` 是元信息，不当作增删。 */
export function diffLineKind(line: string): "add" | "del" | "meta" | "same" {
  if (line.startsWith("---") || line.startsWith("+++") || line.startsWith("@@")) {
    return "meta";
  }
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "same";
}

/**
 * diff 顶部的一句结论：先说字数变化，再说哪几段变了。
 * 后端只给段 key（`prompt_audit.diff_sections` 不解析段标题），这里就照 key 说，
 * 不替它编中文名。
 */
export function summarizePromptDiff(
  diff: Pick<AdminPromptDiff, "left" | "right" | "sections">
): string {
  const delta = diff.right.content_chars - diff.left.content_chars;
  const deltaLabel =
    delta === 0 ? "字数持平" : `字数 ${delta > 0 ? "+" : ""}${formatChars(delta)}`;

  const changed = diff.sections
    .filter((section) => section.status === "changed")
    .map((section) => section.key);
  const missing = diff.sections
    .filter((section) => section.status === "missing")
    .map((section) => section.key);

  const parts: string[] = [];
  if (changed.length) parts.push(`${changed.join("、")} 有变化`);
  if (missing.length) parts.push(`${missing.join("、")} 缺失`);
  if (!parts.length) return `${deltaLabel}，两轮分段一致`;
  return `${deltaLabel}，${parts.join("，")}`;
}
