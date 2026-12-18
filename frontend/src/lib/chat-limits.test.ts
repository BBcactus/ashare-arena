import assert from "node:assert/strict";
import { test } from "node:test";

import { ApiError } from "./api-error.ts";
import {
  MAX_CHAT_CHARS,
  MAX_ROOM_CHARS,
  chatLengthError,
  chatLengthInfo,
  countChars,
  describeChatSendError,
  utf8Bytes,
  validateChatText,
} from "./chat-limits.ts";

test("服务端硬上限：单聊 4000、群聊 2000（与后端一致）", () => {
  assert.equal(MAX_CHAT_CHARS, 4000);
  assert.equal(MAX_ROOM_CHARS, 2000);
});

test("字符计数按 Unicode code point（对齐 Python len），字节按 UTF-8", () => {
  // emoji 在 JS .length 里是 2，在 Python len / 服务端校验里是 1
  assert.equal("😀".length, 2);
  assert.equal(countChars("😀"), 1);
  assert.equal(utf8Bytes("😀"), 4);
  assert.equal(countChars("a😀汉"), 3);
  assert.equal(utf8Bytes("a😀汉"), 1 + 4 + 3);
  const info = chatLengthInfo("😀".repeat(4000), MAX_CHAT_CHARS);
  assert.equal(info.chars, 4000);
  assert.equal(info.over, 0);
  assert.equal(validateChatText("😀".repeat(4000), MAX_CHAT_CHARS), null);
});

test("超限：明确给出超出字数与上限，不静默截断", () => {
  const text = "a".repeat(4001);
  const info = chatLengthInfo(text, MAX_CHAT_CHARS);
  assert.equal(info.chars, 4001);
  assert.equal(info.bytes, 4001);
  assert.equal(info.over, 1);
  assert.equal(
    validateChatText(text, MAX_CHAT_CHARS),
    chatLengthError(1, MAX_CHAT_CHARS)
  );
  assert.equal(chatLengthError(1, 4000), "已超出 1 字（上限 4000 字）");
  assert.equal(
    validateChatText("汉".repeat(2001), MAX_ROOM_CHARS),
    "已超出 1 字（上限 2000 字）"
  );
  assert.equal(validateChatText("汉".repeat(2000), MAX_ROOM_CHARS), null);
});

test("服务端发送错误：412 / 413 / 422 映射为可理解的明确错误", () => {
  const state = describeChatSendError(new ApiError("对话状态已变化", 412));
  assert.equal(state.status, 412);
  assert.equal(state.message, "对话状态已变化");
  assert.equal(state.retryable, true);

  const tooLarge = describeChatSendError(new ApiError("", 413));
  assert.equal(tooLarge.status, 413);
  assert.match(tooLarge.message, /413/);
  assert.equal(tooLarge.retryable, false);

  const invalid = describeChatSendError(new ApiError("正文含非法字符", 422));
  assert.equal(invalid.status, 422);
  assert.equal(invalid.message, "正文含非法字符");

  const network = describeChatSendError(new Error("fetch failed"));
  assert.equal(network.status, null);
  assert.equal(network.message, "fetch failed");
  assert.equal(network.retryable, true);
});
