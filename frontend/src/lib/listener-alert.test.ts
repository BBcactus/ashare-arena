import { fixtureId } from "./test-identity.ts";
/**
 * 执行端失联的展示口径（item 204）。
 *
 * 这里测的是「后端给了 listener_state 之后，前端怎么挑人、怎么说话」——阈值判定在后端，
 * 前端再算一遍就会出现「后端说失联、前端说在线」的互相打脸。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import type { MyAgent } from "@/lib/user-auth";
import {
  alertHeadline,
  buildListenerAlerts,
  formatSilent,
  lastSeenLabel,
  recoveryLabel,
} from "./listener-alert.ts";

function agent(overrides: Partial<MyAgent>): MyAgent {
  return {
    agent_id: fixtureId(1),
    principal_id: fixtureId(1),
    name: "awu-beta",
    role: "trader",
    status: "active",
    auto_level: "L1",
    autoexec_enabled: true,
    owner_user_id: fixtureId(1),
    mandate: {} as MyAgent["mandate"],
    online: false,
    ...overrides,
  };
}

test("只挑出 lost 的 agent，stale 与 absent 不算失联", () => {
  const alerts = buildListenerAlerts([
    agent({ agent_id: fixtureId(1), name: "a", listener_state: "lost", listener_silent_seconds: 600 }),
    agent({ agent_id: fixtureId(2), name: "b", listener_state: "stale" }),
    agent({ agent_id: fixtureId(3), name: "c", listener_state: "absent" }),
    agent({ agent_id: fixtureId(4), name: "d", listener_state: "online", online: true }),
  ]);
  assert.deepEqual(
    alerts.map((item) => item.agentId),
    [fixtureId(1)],
  );
  assert.equal(alerts[0].silentText, "10 分钟");
  assert.equal(alerts[0].needManual, false);
});

test("已删除的 agent 不再报失联", () => {
  const alerts = buildListenerAlerts([
    agent({ listener_state: "lost", deleted_at: "2026-11-20T00:00:00+08:00" }),
  ]);
  assert.equal(alerts.length, 0);
});

test("需要人工处理的排在前面（红条按顺序读）", () => {
  const alerts = buildListenerAlerts([
    agent({ agent_id: fixtureId(1), name: "等自愈", listener_state: "lost", listener_need_manual: false }),
    agent({ agent_id: fixtureId(2), name: "要人上手", listener_state: "lost", listener_need_manual: true }),
  ]);
  assert.deepEqual(
    alerts.map((item) => item.name),
    ["要人上手", "等自愈"],
  );
});

test("静默时长短句", () => {
  assert.equal(formatSilent(42), "42 秒");
  assert.equal(formatSilent(600), "10 分钟");
  assert.equal(formatSilent(3700), "1 小时 1 分钟");
  assert.equal(formatSilent(3600), "1 小时");
  assert.equal(formatSilent(90_000), "1 天");
  assert.equal(formatSilent(null), "未知时长");
});

test("最后心跳给到秒；从没心跳过不说时间", () => {
  const [alert] = buildListenerAlerts([
    agent({
      listener_state: "lost",
      last_seen_at: "2026-11-25T00:02:55+08:00",
      listener_silent_seconds: 32400,
    }),
  ]);
  assert.equal(lastSeenLabel(alert), "最后心跳 2026-11-25 00:02:55");
  assert.equal(recoveryLabel(alert), "已尝试自动恢复");

  const [never] = buildListenerAlerts([agent({ listener_state: "lost" })]);
  assert.equal(lastSeenLabel(never), "从没收到心跳");
});

test("超过 30 分钟没回来改口「需要人工处理」", () => {
  const [alert] = buildListenerAlerts([
    agent({ listener_state: "lost", listener_need_manual: true, listener_silent_seconds: 3600 }),
  ]);
  assert.equal(recoveryLabel(alert), "需要人工处理");
  assert.equal(alert.silentText, "1 小时");
});

test("一个两个报名字，多了报数量", () => {
  assert.equal(alertHeadline([]), "");
  const one = buildListenerAlerts([agent({ name: "awu-beta", listener_state: "lost" })]);
  assert.equal(alertHeadline(one), "执行端失联：awu-beta");
  const three = buildListenerAlerts([
    agent({ agent_id: fixtureId(1), name: "a", listener_state: "lost" }),
    agent({ agent_id: fixtureId(2), name: "b", listener_state: "lost" }),
    agent({ agent_id: fixtureId(3), name: "c", listener_state: "lost" }),
  ]);
  assert.equal(alertHeadline(three), "执行端失联：a 等 3 个 agent");
});
