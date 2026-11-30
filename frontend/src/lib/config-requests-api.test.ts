import assert from "node:assert/strict";
import test from "node:test";

import {
  approvalConfirmation,
  configRequestEmptyMessage,
  removeConfigRequest,
  pendingRequestCount,
  shouldRenderPendingSection,
  validateRejectionNote,
  type ConfigRequest,
} from "./config-request-utils.ts";

const request = (status: ConfigRequest["status"]): ConfigRequest => ({
  id: "request-1",
  agent_id: "agent-1",
  agent_name: "测试 Agent",
  requested_role: "trader",
  current_role: "researcher",
  reason: "申请交易权限",
  status,
  note: null,
  created_at: "2026-11-30T10:00:00+08:00",
  decided_at: null,
});

test("批准确认文案说明立即生效及下单闸门", () => {
  assert.match(approvalConfirmation("测试 Agent", "trader"), /批准后立即生效/);
  assert.match(approvalConfirmation("测试 Agent", "trader"), /下单闸门将按新角色判定/);
});

test("拒绝理由必须为 1 到 500 个非空白字符", () => {
  assert.equal(validateRejectionNote("  "), "请填写拒绝理由");
  assert.equal(validateRejectionNote("原因"), null);
  assert.equal(validateRejectionNote("a".repeat(501)), "拒绝理由不能超过 500 字");
});

test("待审批 badge 只计算 pending 申请", () => {
  assert.equal(pendingRequestCount([request("pending"), request("approved"), request("pending")]), 2);
  assert.equal(pendingRequestCount([]), 0);
});

test("待审批与历史空态文案明确", () => {
  assert.equal(configRequestEmptyMessage("pending"), "暂无待审批的角色变更申请");
  assert.equal(configRequestEmptyMessage("history"), "暂无已处理的申请记录");
});

test("pending 为 0 时角色页待批区块不渲染", () => {
  assert.equal(shouldRenderPendingSection([]), false);
  assert.equal(shouldRenderPendingSection([request("approved"), request("rejected")]), false);
});

test("批准后从待批列表移除对应条目", () => {
  const first = request("pending");
  const second = { ...request("pending"), id: "request-2" };
  assert.deepEqual(removeConfigRequest([first, second], first.id), [second]);
});
