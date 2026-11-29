/**
 * Prompt 审计页的纯逻辑回归测试（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && npm test`。这里钉的是「按什么算」：过滤参数名、分段区间、
 * 空态出口、diff 选择与结论——页面组件只负责渲染，错了这些断言会先红。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  buildPromptBlocks,
  canReadPrompts,
  chunkPromptText,
  diffLineKind,
  formatChars,
  formatSectionShare,
  formatSectionSpan,
  pickAdjacentPromptPair,
  promptEmptyState,
  promptListSearch,
  promptReuseLabel,
  promptSectionBlockKey,
  promptSessionPrefix,
  promptSystemChannelBadge,
  promptTransportLabel,
  promptVariantBadge,
  summarizePromptDiff,
} from "./prompt-audit.ts";

test("列表参数：空值不传，from/to 用文档里的名字，分页永远带上", () => {
  const search = new URLSearchParams(
    promptListSearch({
      page: 3,
      origin: "rule",
      variant: "resume",
      from: "2026-11-24T16:00:00.000Z",
      to: "",
      session_id: "",
      run_id: undefined,
    })
  );
  assert.equal(search.get("page"), "3");
  assert.equal(search.get("page_size"), "20");
  assert.equal(search.get("origin"), "rule");
  assert.equal(search.get("variant"), "resume");
  assert.equal(search.get("from"), "2026-11-24T16:00:00.000Z");
  assert.equal(search.has("to"), false);
  assert.equal(search.has("session_id"), false);
  assert.equal(search.has("run_id"), false);
  // 后端形参是 from_/to_，但查询串必须逐字对齐 §9.2，写错会被静默忽略。
  assert.equal(search.has("from_"), false);
  assert.equal(search.has("to_"), false);
});

test("列表参数：默认分页 1 / 20，run_id 为 0 也传", () => {
  const search = new URLSearchParams(promptListSearch({ run_id: 0 }));
  assert.equal(search.get("page"), "1");
  assert.equal(search.get("page_size"), "20");
  assert.equal(search.get("run_id"), "0");
});

test("变体徽章：轮换 > 退回 > 续用/全量", () => {
  assert.deepEqual(
    promptVariantBadge({ variant: "full", rotated: true, fallback: true }),
    { label: "轮换", tone: "rotated" }
  );
  assert.deepEqual(
    promptVariantBadge({ variant: "full", rotated: false, fallback: true }),
    { label: "全量(退回)", tone: "fallback" }
  );
  assert.deepEqual(
    promptVariantBadge({ variant: "resume", rotated: false, fallback: false }),
    { label: "续用", tone: "resume" }
  );
  assert.deepEqual(
    promptVariantBadge({ variant: "full", rotated: false, fallback: false }),
    { label: "全量", tone: "full" }
  );
});

test("system 通道徽章：null 不画成 inline，有能力走通道才给字数", () => {
  // 老 listener 没上报：null 而不是 inline——「没记录」≠「退回用户消息」。
  assert.equal(
    promptSystemChannelBadge({ system_channel: null, system_chars: null }),
    null
  );
  const inline = promptSystemChannelBadge({ system_channel: "inline", system_chars: 0 });
  assert.equal(inline?.label, "inline");
  assert.equal(inline?.tone, "inline");
  const cli = promptSystemChannelBadge({ system_channel: "cli_flag", system_chars: 12345 });
  assert.equal(cli?.tone, "system");
  assert.equal(cli?.label, "CLI flag");
  assert.match(cli?.hint ?? "", /--append-system-prompt/);
  assert.match(cli?.hint ?? "", /12,345 字/);
  assert.equal(
    promptSystemChannelBadge({ system_channel: "acp_session_new", system_chars: 900 })?.label,
    "ACP 新建"
  );
  assert.equal(
    promptSystemChannelBadge({ system_channel: "reused", system_chars: 0 })?.tone,
    "system"
  );
  assert.equal(
    promptSystemChannelBadge({ system_channel: "reused", system_chars: 0 })?.label,
    "沿用"
  );
});

test("字数：千分位、负数、空值", () => {  assert.equal(formatChars(0), "0");
  assert.equal(formatChars(1234567), "1,234,567");
  assert.equal(formatChars(-1234), "-1,234");
  assert.equal(formatChars(null), "—");
  assert.equal(formatChars(undefined), "—");
});

test("段占比：一位小数，总量为 0 不编 0.0%", () => {
  assert.equal(formatSectionShare(250, 1000), "25.0%");
  assert.equal(formatSectionShare(1, 3), "33.3%");
  assert.equal(formatSectionShare(10, 0), "—");
});

test("段区间与块的 key 用同一套算法", () => {
  assert.equal(formatSectionSpan({ start: 12, end: 148 }), "12–148");
  assert.equal(promptSectionBlockKey({ key: "who", start: 12 }), "who-12");
});

test("端口：ACP/CLI + 客户端 + listener 版本，缺项不补假值", () => {
  assert.equal(
    promptTransportLabel({ transport: "acp", cli: "claude-code", listener_version: "0.8.0" }),
    "ACP · claude-code · 0.8.0"
  );
  assert.equal(
    promptTransportLabel({ transport: "cli", cli: "", listener_version: "" }),
    "CLI"
  );
  assert.equal(
    promptTransportLabel({ transport: "", cli: "", listener_version: "" }),
    "—"
  );
});

test("session 前缀：空 = 新会话（不能显示成空白）", () => {
  assert.equal(promptSessionPrefix(""), "新会话");
  assert.equal(promptSessionPrefix(null), "新会话");
  assert.equal(promptSessionPrefix(" 9f3c1a2b "), "9f3c1a2b");
});

test("复用判定：有原文用原文，没有才回落布尔", () => {
  assert.equal(promptReuseLabel({ reuse_hit: true, verdict: "命中 3 轮前会话" }), "命中 3 轮前会话");
  assert.equal(promptReuseLabel({ reuse_hit: true, verdict: "" }), "命中复用");
  assert.equal(promptReuseLabel({ reuse_hit: false, verdict: "  " }), "未命中，新开会话");
});

test("分段切块：按 section 切，空白间隔不单独成块", () => {
  const content = "AAA\n\nBBB\n\nCCC";
  const { blocks, sectioned } = buildPromptBlocks(content, [
    { key: "who", title: "你是谁", source: "agent.me", start: 0, end: 3 },
    { key: "situation", title: "情况", source: "wake.claim", start: 5, end: 8 },
    { key: "closing", title: "收尾", source: "static.prompt", start: 10, end: 13 },
  ]);
  assert.equal(sectioned, true);
  assert.deepEqual(
    blocks.map((block) => block.text),
    ["AAA", "BBB", "CCC"]
  );
  assert.deepEqual(
    blocks.map((block) => block.key),
    ["who-0", "situation-5", "closing-10"]
  );
});

test("分段切块：非空间隔保留成「无归属」块，偏移仍对得上正文", () => {
  const content = "AAAxxBBB";
  const { blocks, sectioned } = buildPromptBlocks(content, [
    { key: "a", title: "A", source: "agent.me", start: 0, end: 3 },
    { key: "b", title: "B", source: "static.prompt", start: 5, end: 8 },
  ]);
  assert.equal(sectioned, true);
  assert.deepEqual(
    blocks.map((block) => block.title),
    ["A", "（无归属）", "B"]
  );
  for (const block of blocks) {
    assert.equal(content.slice(block.start, block.end), block.text);
  }
});

test("分段切块：区间乱序 / 重叠 / 越界都整份退化成段落切块", () => {
  const content = "AAA\n\nBBB";
  for (const sections of [
    [
      { key: "b", title: "B", source: "", start: 5, end: 8 },
      { key: "a", title: "A", source: "", start: 0, end: 3 },
    ],
    [
      { key: "a", title: "A", source: "", start: 0, end: 5 },
      { key: "b", title: "B", source: "", start: 3, end: 8 },
    ],
    [{ key: "a", title: "A", source: "", start: 0, end: 99 }],
  ]) {
    const { blocks, sectioned } = buildPromptBlocks(content, sections);
    assert.equal(sectioned, false);
    assert.equal(blocks.map((block) => block.text).join(""), content);
  }
});

test("分段切块：透传 segment，gap/tail/退化块为空串", () => {
  const content = "AAAxxBBB";
  const { blocks, sectioned } = buildPromptBlocks(content, [
    { key: "who", title: "你是谁", source: "agent.me", start: 0, end: 3, segment: "static" },
    {
      key: "situation",
      title: "情况",
      source: "wake.claim",
      start: 5,
      end: 8,
      segment: "dynamic",
    },
  ]);
  assert.equal(sectioned, true);
  assert.deepEqual(
    blocks.map((block) => [block.title, block.segment]),
    [
      ["你是谁", "static"],
      ["（无归属）", ""],
      ["情况", "dynamic"],
    ]
  );

  // 退化分块没有静态/动态信息，全部为空串，页面据此保持平铺。
  const degraded = buildPromptBlocks("AAA\n\nBBB", []);
  assert.equal(degraded.sectioned, false);
  assert.deepEqual(
    degraded.blocks.map((block) => block.segment),
    [""]
  );
});

test("无分段：长段落硬切，偏移能拼回原文", () => {
  const content = "a".repeat(5000);
  const chunks = chunkPromptText(content);
  assert.deepEqual(
    chunks.map((chunk) => chunk.end - chunk.start),
    [2000, 2000, 1000]
  );
  assert.equal(chunks.map((chunk) => chunk.text).join(""), content);
});

test("无分段：短段落按空行聚合，空正文不出块", () => {
  assert.deepEqual(chunkPromptText(""), []);
  const chunks = chunkPromptText("aa\n\nbb\n\ncc", 3);
  assert.deepEqual(
    chunks.map((chunk) => chunk.text),
    ["aa\n\nbb", "cc"]
  );
});

test("diff 默认选同 agent 相邻两轮，左旧右新", () => {
  assert.equal(pickAdjacentPromptPair([]), null);
  assert.equal(pickAdjacentPromptPair([{ id: 7 }]), null);
  assert.deepEqual(
    pickAdjacentPromptPair([{ id: 9 }, { id: 7 }, { id: 3 }]),
    { left: 7, right: 9 }
  );
});

test("权限：agent:prompt:read 或 *，super_admin 直通", () => {
  assert.equal(canReadPrompts(["agent:prompt:read"]), true);
  assert.equal(canReadPrompts(["*"]), true);
  assert.equal(canReadPrompts([], true), true);
  assert.equal(canReadPrompts(["agent:agent:read"]), false);
  assert.equal(canReadPrompts(null), false);
  assert.equal(canReadPrompts(undefined), false);
});

test("空态：未上报只写「本轮无 prompt 记录」，过滤后单独一档", () => {
  assert.equal(promptEmptyState("no-record").title, "本轮无 prompt 记录");
  assert.equal(promptEmptyState("filtered").title, "没有符合条件的轮次");
  assert.match(promptEmptyState("permission").hint ?? "", /agent:prompt:read/);
  assert.equal(promptEmptyState("error", " 500 ").hint, "500");
  assert.equal(promptEmptyState("error", "").hint, undefined);
});

test("空态：老 listener 与「有上报能力但这轮没快照」文案不同", () => {
  const legacy = promptEmptyState("old-listener", "0.7.0");
  assert.equal(legacy.title, "本轮无 prompt 记录");
  assert.match(legacy.hint ?? "", /0\.7\.0/);
  assert.match(legacy.hint ?? "", /prompt_audit/);
  // 没有版本号也不能拼出「listener  还不上报」这种双空格
  assert.equal(promptEmptyState("old-listener").hint?.includes("  "), false);
  assert.match(promptEmptyState("no-record").hint ?? "", /上报失败/);
});

test("diff 结论：字数变化 + 哪几段变了", () => {
  const base = {
    left: { id: 1, session_id: "wake:1", variant: "full" as const, content_chars: 1000 },
    right: { id: 2, session_id: "wake:2", variant: "resume" as const, content_chars: 1032 },
  };
  assert.equal(
    summarizePromptDiff({
      ...base,
      sections: [
        { key: "situation", status: "changed", chars_delta: 32 },
        { key: "who", status: "same", chars_delta: 0 },
      ],
    }),
    "字数 +32，situation 有变化"
  );
  assert.equal(
    summarizePromptDiff({ ...base, sections: [{ key: "who", status: "same", chars_delta: 0 }] }),
    "字数 +32，两轮分段一致"
  );
  assert.equal(
    summarizePromptDiff({
      ...base,
      sections: [{ key: "owner_notes", status: "missing", chars_delta: -12 }],
    }),
    "字数 +32，owner_notes 缺失"
  );
});

test("diff 行着色：---/+++/@@ 是元信息，不算增删", () => {
  assert.equal(diffLineKind("--- left"), "meta");
  assert.equal(diffLineKind("+++ right"), "meta");
  assert.equal(diffLineKind("@@ -1 +1 @@"), "meta");
  assert.equal(diffLineKind("+新增"), "add");
  assert.equal(diffLineKind("-删除"), "del");
  assert.equal(diffLineKind(" 上下文"), "same");
  assert.equal(diffLineKind(""), "same");
});
