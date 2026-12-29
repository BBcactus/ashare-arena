/**
 * 群聊失败行「恢复跟随本地默认」参数收窄（纯逻辑）。
 *
 * 模型覆盖是 agent 级：每个失败行只绑定自己的目标 agent，清除中/清除失败也只回显给
 * 该 agent 的行；缺目标或父层没给回调时不生成任何重置入口/假状态。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { roomModelResetProps } from "./room-model-reset.ts";

const ALPHA = "11111111-1111-4111-8111-111111111111";
const BETA = "33333333-3333-4333-8333-333333333333";

test("按目标 agent 触发清除回调，只有目标 agent 显示清除中与错误", () => {
  const calls: string[] = [];
  const error = { agentId: ALPHA, message: "清除模型覆盖失败" };
  const alpha = roomModelResetProps(
    ALPHA,
    (agentId) => calls.push(agentId),
    ALPHA,
    error,
  );
  assert.equal(alpha.resettingModelOverride, true);
  assert.equal(alpha.resetModelOverrideError, "清除模型覆盖失败");
  assert.ok(alpha.onResetModelOverride);
  alpha.onResetModelOverride();
  assert.deepEqual(calls, [ALPHA]);

  const beta = roomModelResetProps(
    BETA,
    (agentId) => calls.push(agentId),
    ALPHA,
    error,
  );
  assert.equal(beta.resettingModelOverride, false);
  assert.equal(beta.resetModelOverrideError, null);
  assert.ok(beta.onResetModelOverride);
  beta.onResetModelOverride();
  assert.deepEqual(calls, [ALPHA, BETA]);
});

test("缺目标 agent 或父层未注入回调：不提供重置入口，不泄漏加载/错误态", () => {
  const calls: string[] = [];
  const error = { agentId: ALPHA, message: "清除模型覆盖失败" };
  for (const props of [
    roomModelResetProps(null, (id) => calls.push(id), ALPHA, error),
    roomModelResetProps("   ", (id) => calls.push(id), ALPHA, error),
    roomModelResetProps(ALPHA, undefined, ALPHA, error),
  ]) {
    assert.equal(props.onResetModelOverride, undefined);
    assert.equal(props.resettingModelOverride, false);
    assert.equal(props.resetModelOverrideError, null);
  }
  assert.deepEqual(calls, []);
});
