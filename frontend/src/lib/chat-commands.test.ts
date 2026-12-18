/**
 * chat 原生指令解析的口径测试（`node --test`，纯函数）。
 *
 * 覆盖的是「前后端必须一致」的那几条：`/new` 不收参数、`/resume` 只接一个序号或 id、
 * 未知指令本地拦住、只打个 `/` 不发出去。改口径时先看服务端
 * `app/agent/application/acp_sessions.py::parse_chat_command`。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  CHAT_COMMANDS,
  formatSessionTokens,
  matchChatCommands,
  parseChatInput,
  readAcpSessionList,
  readChatCommandResult,
} from "./chat-commands.ts";
import type { AcpSessionListResult, ChatCommandResult } from "./agent-types.ts";
import type { ToolResult } from "./types.ts";

test("打 / 列出全部指令，前缀匹配只留命中的", () => {
  assert.deepEqual(
    matchChatCommands("/").map((item) => item.name),
    CHAT_COMMANDS.map((item) => item.name)
  );
  assert.deepEqual(
    matchChatCommands("/re").map((item) => item.name),
    ["resume"]
  );
  assert.deepEqual(matchChatCommands("/xyz").map((item) => item.name), []);
  assert.deepEqual(matchChatCommands("你好").map((item) => item.name), []);
});

test("普通文本原样发，前后空白去掉", () => {
  assert.deepEqual(parseChatInput("  今天大盘怎么样  "), {
    kind: "message",
    text: "今天大盘怎么样",
  });
});

test("/new 不带参数是指令，带参数本地就拒", () => {
  assert.deepEqual(parseChatInput("/new"), {
    kind: "command",
    name: "new",
    arg: "",
    text: "/new",
  });
  const rejected = parseChatInput("/new 123");
  assert.equal(rejected.kind, "unknown");
  assert.match(rejected.kind === "unknown" ? rejected.reason : "", /不接受参数/);
});

test("/resume 无参是列列表，带一个参数是恢复，多于一个拒", () => {
  assert.deepEqual(parseChatInput("/resume"), {
    kind: "command",
    name: "resume",
    arg: "",
    text: "/resume",
  });
  assert.deepEqual(parseChatInput("/resume 2"), {
    kind: "command",
    name: "resume",
    arg: "2",
    text: "/resume 2",
  });
  assert.equal(parseChatInput("/resume 2 3").kind, "unknown");
});

test("指令大小写不敏感（CLI 侧习惯不一致，前端统一小写判断）", () => {
  assert.equal(parseChatInput("/NEW").kind, "command");
  assert.equal(parseChatInput("/Resume 1").kind, "command");
});

test("未知指令：不发出去，说明可用哪两条", () => {
  const parsed = parseChatInput("/model gpt");
  assert.equal(parsed.kind, "unknown");
  assert.match(parsed.kind === "unknown" ? parsed.reason : "", /\/new/);
  assert.match(parsed.kind === "unknown" ? parsed.reason : "", /\/resume/);
});

test("只打了个 / 算半成品，不发送", () => {
  assert.deepEqual(parseChatInput("/"), { kind: "partial" });
});

test("吞吐展示：零值给占位，上千折 k", () => {
  assert.equal(formatSessionTokens(0), "—");
  assert.equal(formatSessionTokens(-1), "—");
  assert.equal(formatSessionTokens(940), "940");
  assert.equal(formatSessionTokens(12_340), "12.3k");
});

function envelope<T>(fact: T | null, gap: string | null = null): ToolResult<T> {
  return { fact, gap, evidence: "test", as_of: null };
}

test("/new 成功：fact.applied=true 才算已切换，并保留服务端文案", () => {
  const outcome = readChatCommandResult(
    envelope<ChatCommandResult>({
      command: "new",
      applied: true,
      archived: true,
      message: "已切换新会话，下一轮从空白上下文开始",
    })
  );
  assert.equal(outcome.kind, "applied");
  if (outcome.kind === "applied") {
    assert.equal(outcome.result.message, "已切换新会话，下一轮从空白上下文开始");
  }
});

test("/new 被拒：applied=false 用 reason 提示，不冒充成功", () => {
  const outcome = readChatCommandResult(
    envelope<ChatCommandResult>({
      command: "new",
      applied: false,
      reason: "本轮回复仍在进行，先中断再开新会话",
    })
  );
  assert.deepEqual(outcome, {
    kind: "rejected",
    message: "本轮回复仍在进行，先中断再开新会话",
  });
});

test("/resume 无参：fact.list + items 原样进入列表态", () => {
  const items = [
    {
      index: 1,
      session_id: "sess-1",
      ended_at: "2026-12-17T10:00:00+08:00",
      turns: 3,
      total_tokens: 1200,
      context_tokens: 300,
      summary: "看今天的涨停池",
      current: true,
    },
  ];
  const outcome = readChatCommandResult(
    envelope<ChatCommandResult>({
      command: "resume",
      list: true,
      supported: true,
      enabled: true,
      cli: "claude",
      limit: 10,
      items,
      message: "",
    })
  );
  assert.equal(outcome.kind, "list");
  if (outcome.kind === "list") {
    assert.equal(outcome.result.items.length, 1);
    assert.equal(outcome.result.items[0].session_id, "sess-1");
    assert.equal(outcome.result.supported, true);
  }
});

test("指令信封有 gap / 无 fact：如实作为错误，不当成成功", () => {
  assert.deepEqual(readChatCommandResult(envelope<ChatCommandResult>(null, "会话记录不可用")), {
    kind: "error",
    message: "会话记录不可用",
  });
  assert.deepEqual(readChatCommandResult(envelope<ChatCommandResult>(null)), {
    kind: "error",
    message: "服务端没有返回指令结果",
  });
  assert.deepEqual(readChatCommandResult(undefined), {
    kind: "error",
    message: "服务端没有返回指令结果",
  });
  // 列表缺 items 也不能假装空列表
  assert.equal(
    readChatCommandResult(
      envelope<ChatCommandResult>({ command: "resume", list: true } as ChatCommandResult)
    ).kind,
    "error"
  );
});

test("会话列表信封：fact 正常返回，gap / 缺 fact / 坏 items 如实报错", () => {
  const fact: AcpSessionListResult = {
    command: "resume",
    list: true,
    supported: true,
    enabled: true,
    cli: "claude",
    limit: 10,
    items: [
      {
        index: 1,
        session_id: "sess-1",
        ended_at: "2026-12-17T10:00:00+08:00",
        turns: 2,
        total_tokens: 0,
        context_tokens: 0,
        summary: "",
        current: false,
      },
    ],
    message: "",
  };
  assert.deepEqual(readAcpSessionList(envelope(fact)), { fact, error: null });
  assert.deepEqual(
    readAcpSessionList(envelope<AcpSessionListResult>(null, "历史会话读取失败")),
    {
      fact: null,
      error: "历史会话读取失败",
    }
  );
  assert.deepEqual(readAcpSessionList(envelope<AcpSessionListResult>(null)), {
    fact: null,
    error: "服务端没有返回会话列表",
  });
  assert.deepEqual(
    readAcpSessionList(envelope({ ...fact, items: undefined } as unknown as AcpSessionListResult)),
    { fact: null, error: "服务端返回的会话列表格式不完整" }
  );
});
