import assert from "node:assert/strict";
import { test } from "node:test";

import { ApiError } from "./api-error.ts";
import {
  chatLengthInfo,
  countChars,
  describeChatSendError,
  utf8Bytes,
} from "./chat-limits.ts";

test("聊天正文不设字符硬上限：超过旧 4000/2000 仍正常计数，交给服务端完整接收", () => {
  const longText = "长".repeat(4001) + "😀🚀";
  const info = chatLengthInfo(longText);
  assert.equal(info.chars, 4003);
  assert.equal(info.bytes, 4001 * 3 + 8);
  assert.equal("over" in info, false);

  const roomText = "房".repeat(2001) + "😀";
  assert.equal(chatLengthInfo(roomText).chars, 2002);
});

test("字符计数按 Unicode code point（对齐 Python len），字节按 UTF-8", () => {
  // emoji 在 JS .length 里是 2，在 Python len / 服务端计数里是 1
  assert.equal("😀".length, 2);
  assert.equal(countChars("😀"), 1);
  assert.equal(utf8Bytes("😀"), 4);
  assert.equal(countChars("a😀汉"), 3);
  assert.equal(utf8Bytes("a😀汉"), 1 + 4 + 3);
  const info = chatLengthInfo("😀".repeat(4000));
  assert.equal(info.chars, 4000);
  assert.equal(info.bytes, 16000);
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
