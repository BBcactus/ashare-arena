/**
 * 流式气泡按 batchId 重挂载的接线回归。
 *
 * 浏览器实测发现：同一位置的 `StreamingBubble` 若不带稳定 key，上一轮的组件本地
 * 状态会带到下一个 batch/下一轮。现在过程的显隐全部由 props + 偏好派生（没有本地
 * 展开 state），仍保留按 batchId 重挂载作为回归护栏，避免以后再加本地状态时串轮。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import ts from "typescript";

const ROOT = resolve(import.meta.dirname, "..");
const SCRIPT_KIND = ts.ScriptKind.TSX;

function keyExpressions(file: string, tagName: string): string[] {
  const source = readFileSync(resolve(ROOT, file), "utf8");
  const sourceFile = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, SCRIPT_KIND);
  const keys: string[] = [];
  const visit = (node: ts.Node) => {
    if (
      (ts.isJsxSelfClosingElement(node) || ts.isJsxOpeningElement(node)) &&
      node.tagName.getText(sourceFile) === tagName
    ) {
      for (const prop of node.attributes.properties) {
        if (ts.isJsxAttribute(prop) && prop.name.getText(sourceFile) === "key") {
          keys.push(prop.initializer?.getText(sourceFile) ?? "");
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sourceFile);
  return keys;
}

test("AgentChat 的 StreamingBubble 按 activeStream.batchId 重挂载，避免本地状态串轮次", () => {
  const keys = keyExpressions("components/chat/agent-chat.tsx", "StreamingBubble");
  assert.equal(keys.length, 1);
  assert.match(keys[0], /activeStream\.batchId/);
});

test("群聊流式占位按 batchId 重挂载（已落库消息行按 message.id 重挂载）", () => {
  const keys = keyExpressions("components/chat/room-thread.tsx", "RoomTurnBubble");
  assert.equal(keys.length, 1);
  assert.match(keys[0], /batchId/);
});
