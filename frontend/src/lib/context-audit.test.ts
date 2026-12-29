/**
 * 上下文管理页纯逻辑单测（item 243 S3）。
 *
 * 只测**展示口径**：一行显示什么、缺失时显示什么、「未发送」怎么标。
 * 不测 DOM——页面组件的排版由 `npm run lint` 与手测兜底，这里钉住
 * 「同一份后端数据在表格里长什么样」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type {
  AdminContextPrompt,
  AdminContextSessionItem,
  AdminContextTurn,
} from "./admin-api.ts";
import {
  contextEmptyState,
  contextSessionRow,
  contextSessionSearch,
  contextTurnRow,
  contextVariantBadge,
  countStaticHashRebuilds,
  formatContextSectionSpan,
  formatDurationMs,
  formatDurationSeconds,
  injectionLabel,
  isStaticHashRebuild,
  nextTurnIndex,
  environmentLabel,
  nativeMemoryHint,
  nativeMemoryLabel,
  originSummary,
  partitionPrompts,
  providerLabel,
  resumeCapabilityLabel,
  sessionActionLabel,
  transportLabel,
  pickAdjacentTurnPair,
  sessionCopyValue,
  sessionShortId,
  STATIC_SECTION_KEYS,
  staticSections,
  toolResultLabel,
  truncateText,
} from "./context-audit.ts";

/** 固定格式，避免单测依赖 `Intl` 的时区输出。 */
const formatTime = (iso: string | null | undefined): string => iso ?? "—";

function makeSession(
  overrides: Partial<AdminContextSessionItem> = {}
): AdminContextSessionItem {
  return {
    context_session_id: "0f3a9c1e-8b2d-4a77-9c55-1d2e3f4a5b6c",
    session_key: "0f3a9c1e-8b2d-4a77-9c55-1d2e3f4a5b6c",
    reported: true,
    cli: "claude",
    transport: "acp",
    listener_version: "0.3.1",
    turns: 12,
    prompt_rows: 24,
    full_used: 3,
    resume_used: 9,
    unused_full: 6,
    first_at: "2026-11-26T10:00:00+08:00",
    last_at: "2026-11-26T10:02:30+08:00",
    duration_seconds: 150,
    tokens: { total: 12345, delta: 678, samples: 12 },
    origins: { "human:room": 7, scheduler: 5 },
    load_failed: 0,
    last_verdict: "system 段变更（abc→def），旧会话不再复用",
    last_session_action: "new",
    resume_supported: true,
    resume_method: "session/resume",
    ...overrides,
  };
}

function makeTurn(overrides: Partial<AdminContextTurn> = {}): AdminContextTurn {
  return {
    run_id: 42,
    session_id: "sess-1",
    batch_id: "batch-1",
    at: "2026-11-26T10:00:00+08:00",
    origin: "human:room",
    access: "full",
    state: "completed",
    outcome: "acted",
    failure_reason: null,
    started_at: "2026-11-26T10:00:00+08:00",
    ended_at: "2026-11-26T10:00:42+08:00",
    used: {
      prompt_id: 101,
      variant: "full",
      attempt: 1,
      used: true,
      content_chars: 4321,
      truncated: false,
      system_channel: "acp_session_new",
      system_chars: 1200,
    },
    variants: [],
    unused_full: 0,
    verdict: null,
    total_tokens: 900,
    load_failed: false,
    session_action: "new",
    resume_supported: true,
    resume_method: "session/resume",
    tool_calls: 2,
    ...overrides,
  };
}

test("sessionShortId 使用会话 id 的前八位", () => {
  assert.equal(sessionShortId(makeSession()), "0f3a9c1e");
  assert.equal(sessionShortId({ context_session_id: null }), "—");
});

test("sessionCopyValue：缺少会话 id 时不能复制", () => {
  assert.equal(sessionCopyValue(makeSession()), "0f3a9c1e-8b2d-4a77-9c55-1d2e3f4a5b6c");
  assert.equal(sessionCopyValue(makeSession({ context_session_id: null })), null);
  assert.equal(sessionCopyValue(makeSession({ context_session_id: "   " })), null);
});

test("注入计数：只算真正发送的，unused_full 不进式子", () => {
  assert.equal(injectionLabel(makeSession()), "新会话 3 / 续用 9");
  assert.equal(
    injectionLabel({ full_used: 0, resume_used: 0 }),
    "新会话 0 / 续用 0"
  );
  // unused_full 再大也不影响这两个数字。
  assert.equal(
    injectionLabel(makeSession({ full_used: 1, resume_used: 0, unused_full: 99 })),
    "新会话 1 / 续用 0"
  );
});

test("contextSessionRow：每列都从对应字段来，缺失给 —", () => {
  const view = contextSessionRow(makeSession(), formatTime);
  assert.equal(view.sessionId, "0f3a9c1e");
  assert.equal(view.copyValue, "0f3a9c1e-8b2d-4a77-9c55-1d2e3f4a5b6c");
  assert.equal(
    view.range,
    "2026-11-26T10:00:00+08:00 → 2026-11-26T10:02:30+08:00"
  );
  assert.equal(view.duration, "2 分 30 秒");
  assert.equal(view.turns, "12");
  assert.equal(view.injection, "新会话 3 / 续用 9");
  assert.equal(view.tokenTotal, "12,345");
  assert.equal(view.tokenDelta, "+678");
  assert.deepEqual(
    view.origins.map((item) => item.label),
    ["用户 #room", "调度"]
  );
  assert.equal(view.environment, "ACP · claude · 0.3.1");
  assert.equal(view.environmentMuted, false);
  assert.equal(view.listenerVersion, "0.3.1");
  assert.equal(view.lastAction, "新会话");
  assert.equal(view.resumeCapability, "支持 · session/resume");
  // verdict 截断后带省略号，完整值留在 title 里。
  assert.ok(view.verdict.endsWith("…"));
  assert.equal(view.verdictFull, "system 段变更（abc→def），旧会话不再复用");
});

test("Admin 展示实际 transport/provider 与恢复能力：从 ACP 上报事实取值，不按 CLI 猜", () => {
  assert.equal(transportLabel("acp"), "ACP");
  assert.equal(transportLabel("cli"), "CLI");
  assert.equal(providerLabel("dsh"), "DSH");
  assert.equal(providerLabel("claude"), "claude");
  assert.equal(environmentLabel("acp", "dsh"), "ACP · DSH");

  const dsh = contextSessionRow(
    makeSession({
      cli: "dsh",
      transport: "acp",
      last_session_action: "resumed",
      resume_supported: true,
      resume_method: "session/resume",
      full_used: 1,
      resume_used: 2,
    }),
    formatTime
  );
  assert.equal(dsh.environment, "ACP · DSH · 0.3.1");
  assert.equal(dsh.injection, "新会话 1 / 续用 2");
  assert.equal(dsh.lastAction, "续用");
  assert.equal(dsh.resumeCapability, "支持 · session/resume");

  assert.equal(sessionActionLabel("new"), "新会话");
  assert.equal(sessionActionLabel("resumed"), "续用");
  assert.equal(sessionActionLabel(null), "未知");
  assert.equal(resumeCapabilityLabel(true, "session/resume"), "支持 · session/resume");
  assert.equal(resumeCapabilityLabel(false, "session/resume"), "不支持");
  assert.equal(resumeCapabilityLabel(null, "session/resume"), "未知");
  assert.equal(resumeCapabilityLabel(true, ""), "支持");

  const unknown = contextSessionRow(
    makeSession({
      cli: "dsh",
      transport: "acp",
      last_session_action: null,
      resume_supported: null,
      resume_method: null,
    }),
    formatTime
  );
  assert.equal(unknown.lastAction, "未知");
  assert.equal(unknown.resumeCapability, "未知");
});

test("contextSessionRow：缺报字段使用占位符", () => {
  const view = contextSessionRow(
    makeSession({
      context_session_id: null,
      session_key: "",
      reported: false,
      listener_version: "",
      tokens: { total: null, delta: null, samples: 0 },
      first_at: null,
      last_at: "2026-11-26T10:02:30+08:00",
      last_verdict: null,
    }),
    formatTime
  );
  assert.equal(view.sessionId, "—");
  assert.equal(view.copyValue, null);
  assert.equal(view.environmentMuted, true);
  assert.equal(view.listenerVersion, "—");
  assert.equal(view.tokenTotal, "—");
  assert.equal(view.tokenDelta, "—");
  assert.equal(view.verdict, "—");
  assert.equal(view.verdictFull, null);
  // 只有 last_at 时不要拼出「— → x」。
  assert.equal(view.range, "2026-11-26T10:02:30+08:00");
});

test("变体徽章：未发送是独立一档，不是灰色全量", () => {
  assert.deepEqual(
    contextVariantBadge({
      variant: "full",
      used: false,
      content_chars: 100,
      truncated: false,
    }),
    {
      label: "未发送",
      tone: "unused",
      hint: "variant=full，生成了但没有发送",
    }
  );
  assert.equal(
    contextVariantBadge({
      variant: "full",
      used: true,
      content_chars: 100,
      truncated: false,
    }).label,
    "全量"
  );
  assert.equal(
    contextVariantBadge({
      variant: "resume",
      used: true,
      content_chars: 100,
      truncated: false,
    }).label,
    "续用"
  );
});

test("partitionPrompts：used=false 一律进未发送", () => {
  const sent = { sent: true, used: true, variant: "full" } as AdminContextPrompt;
  const unsent = {
    sent: false,
    used: false,
    variant: "full",
  } as AdminContextPrompt;
  const inconsistent = {
    sent: true,
    used: false,
    variant: "resume",
  } as AdminContextPrompt;
  const result = partitionPrompts([sent, unsent, inconsistent]);
  assert.deepEqual(result.sent, [sent]);
  assert.deepEqual(result.alternates, [unsent, inconsistent]);
});

test("轮次行：没发送时变体徽章为空，工具数缺失给 —", () => {
  const view = contextTurnRow(makeTurn(), formatTime);
  assert.equal(view.runId, "#42");
  assert.equal(view.origin, "用户 #room");
  assert.equal(view.state, "completed / acted");
  assert.equal(view.variant?.label, "全量");
  assert.equal(view.sessionAction, "新会话");
  assert.equal(view.tokens, "900");
  assert.equal(view.tools, "2");

  const empty = contextTurnRow(
    makeTurn({ used: null, total_tokens: null, tool_calls: null, state: null, outcome: null }),
    formatTime
  );
  assert.equal(empty.variant, null);
  assert.equal(empty.tokens, "—");
  assert.equal(empty.tools, "—");
  assert.equal(empty.state, "—");
});

test("static hash 变更次数只认 verdict 原文前缀", () => {
  assert.equal(isStaticHashRebuild("system 段变更（abc→def）"), true);
  assert.equal(isStaticHashRebuild("   system 段变更（abc→def）"), true);
  assert.equal(isStaticHashRebuild("工作目录已变"), false);
  assert.equal(isStaticHashRebuild(null), false);
  assert.equal(
    countStaticHashRebuilds([
      { verdict: "system 段变更（a→b）" },
      { verdict: "工作目录已变" },
      { verdict: "system 段变更（b→c）" },
      { verdict: null },
    ]),
    2
  );
});

test("pickAdjacentTurnPair：跳过没发送的轮次，左旧右新", () => {
  assert.deepEqual(
    pickAdjacentTurnPair([
      makeTurn({
        used: { ...makeTurn().used!, prompt_id: 300 },
      }),
      makeTurn({ used: null }),
      makeTurn({ used: { ...makeTurn().used!, prompt_id: 200 } }),
    ]),
    { left: 200, right: 300 }
  );
  assert.equal(pickAdjacentTurnPair([makeTurn(), makeTurn({ used: null })]), null);
  assert.equal(pickAdjacentTurnPair([]), null);
});

test("nextTurnIndex：越界停在原地，空列表给 -1", () => {
  assert.equal(nextTurnIndex(0, 1, 3), 1);
  assert.equal(nextTurnIndex(0, -1, 3), 0);
  assert.equal(nextTurnIndex(2, 1, 3), 2);
  assert.equal(nextTurnIndex(-1, 1, 3), 0);
  assert.equal(nextTurnIndex(-1, -1, 3), 2);
  assert.equal(nextTurnIndex(0, 1, 0), -1);
});

test("静态段直接按后端 segment 过滤，动态段不混入", () => {
  const section = (key: string, segment: "static" | "dynamic") => ({
    key,
    title: key,
    source: "static.prompt",
    start: 0,
    end: 1,
    chars: 1,
    truncated: false,
    segment,
  });
  assert.deepEqual(
    staticSections([
      section("situation", "dynamic"),
      section("closing", "static"),
      section("who", "static"),
    ]).map((item) => item.key),
    ["closing", "who"]
  );
  assert.deepEqual(staticSections([]), []);
});

test("静态段清单与后端 11 个 system 段同序（只用于占位展示）", () => {
  assert.deepEqual(
    [...STATIC_SECTION_KEYS],
    [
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
    ]
  );
});

test("分段区间缺失时显示 —，不当 0–0", () => {
  assert.equal(formatContextSectionSpan({ start: 0, end: 12 }), "0–12");
  assert.equal(formatContextSectionSpan({ start: null, end: null }), "—");
});

test("时长：秒 / 分 / 小时三档，null 给 —", () => {
  assert.equal(formatDurationSeconds(null), "—");
  assert.equal(formatDurationSeconds(0), "0 秒");
  assert.equal(formatDurationSeconds(59), "59 秒");
  assert.equal(formatDurationSeconds(90), "1 分 30 秒");
  assert.equal(formatDurationSeconds(3700), "1 小时 1 分");
  assert.equal(formatDurationMs(null), "—");
  assert.equal(formatDurationMs(12), "12ms");
  assert.equal(formatDurationMs(1500), "1.5s");
  assert.equal(formatDurationMs(90_000), "1m30s");
});

test("工具结果一句话：未上报不说成空结果", () => {
  assert.equal(
    toolResultLabel({ status: "ok", chars: 1234, unreported: false }),
    "ok · 1,234 字"
  );
  assert.equal(
    toolResultLabel({ status: "", chars: 0, unreported: true }),
    "结果未上报"
  );
  assert.equal(toolResultLabel(null), "无结果事件");
});

test("originSummary：按轮数倒序，同数稳定排序", () => {
  assert.deepEqual(
    originSummary({ scheduler: 2, "human:room": 5, rule: 2 }).map(
      (item) => item.origin
    ),
    ["human:room", "rule", "scheduler"]
  );
  assert.deepEqual(originSummary(undefined), []);
  assert.deepEqual(originSummary({ scheduler: 0 }), []);
});

test("contextSessionSearch：游标分页带 limit，不带 page", () => {
  const search = new URLSearchParams(
    contextSessionSearch({ from: "2026-11-01T00:00:00Z", cli: "claude" })
  );
  assert.equal(search.get("from"), "2026-11-01T00:00:00Z");
  assert.equal(search.get("cli"), "claude");
  assert.equal(search.get("limit"), "20");
  assert.equal(search.get("page"), null);
  assert.equal(
    new URLSearchParams(contextSessionSearch({ cursor: "c1", limit: 50 })).get(
      "cursor"
    ),
    "c1"
  );
});

test("三种空态分别展示", () => {
  const titles = new Set(
    (["no-record", "old-listener", "filtered"] as const).map(
      (kind) => contextEmptyState(kind).title
    )
  );
  assert.equal(titles.size, 3);
  assert.match(contextEmptyState("old-listener", "0.2.0").hint ?? "", /0\.2\.0/);
});

test("truncateText：短文本不截，空文本给空串", () => {
  assert.equal(truncateText("abc", 10), "abc");
  assert.equal(truncateText("", 10), "");
  assert.equal(truncateText(null, 10), "");
  assert.equal(truncateText("abcdef", 4), "abc…");
});

test("nativeMemory：只按适配器上报显示三态，未知带原因", () => {
  assert.equal(nativeMemoryLabel(undefined), "未知");
  assert.equal(nativeMemoryLabel({ supported: "unknown", enabled: "unknown" }), "未知");
  assert.equal(nativeMemoryLabel({ supported: "supported", enabled: "enabled" }), "已启用");
  assert.equal(nativeMemoryLabel({ supported: "supported", enabled: "disabled" }), "未启用");
  assert.equal(
    nativeMemoryHint({
      supported: "unknown",
      enabled: "unknown",
      reason: "当前适配器没有可验证的本地原生记忆信号",
    }),
    "探测能力：未知 · 当前适配器没有可验证的本地原生记忆信号"
  );
  const enabledHint = nativeMemoryHint({
    supported: "supported",
    enabled: "enabled",
    reason: "Claude 设置 autoMemoryEnabled=true",
  });
  assert.match(enabledHint, /探测能力：支持/);
  assert.match(enabledHint, /Claude 设置 autoMemoryEnabled=true/);
  assert.match(enabledHint, /内容可能重复/);
  assert.doesNotMatch(
    nativeMemoryHint({ supported: "supported", enabled: "disabled", reason: "过期原因" }),
    /内容可能重复/
  );
});
