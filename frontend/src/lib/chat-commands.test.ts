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
} from "./chat-commands.ts";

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
