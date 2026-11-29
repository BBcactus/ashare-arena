import { fixtureId } from "./test-identity.ts";
/**
 * 本场提示词 / 下发状态纯函数的用例（`node --test src/lib/*.test.ts`）。
 *
 * 钉住三件事：
 * 1. 未下发排在前（这一块要回答「谁没收到」）；
 * 2. 未下发不显示假时间（`announcedAt` 保持 null，不拿 `entry_status` 凑）；
 * 3. 版本号只从 `prompt_version` 来，老赛事没版本就照实说「没有」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { Contest, ContestAnnouncementFact } from "./competition-types.ts";
import {
  dispatchRows,
  dispatchStatusText,
  dispatchSummary,
  promptMeta,
} from "./contest-announcements.ts";

function fact(
  items: ContestAnnouncementFact["items"]
): ContestAnnouncementFact {
  return {
    contest_id: 7,
    prompt_version: 1,
    items,
    count: items.length,
    announced_count: items.filter((item) => item.announced).length,
  };
}

const delivered = (agentId: number, announcedAt = "2026-11-24T09:25:00+08:00") => ({
  agent_id: fixtureId(agentId),
  entry_status: "active" as const,
  account_id: fixtureId(100) + agentId,
  announced: true,
  announced_at: announcedAt,
  prompt_version: 1,
});

const pending = (agentId: number) => ({
  agent_id: fixtureId(agentId),
  entry_status: "active" as const,
  account_id: fixtureId(100) + agentId,
  announced: false,
  announced_at: null,
  prompt_version: 1,
});

test("未下发排在前，同组内按 agent_id 升序", () => {
  const rows = dispatchRows(fact([delivered(3), pending(9), delivered(5), pending(2)]));

  assert.deepEqual(
    rows.map((row) => row.agentId),
    [2, 9, 3, 5].map(fixtureId)
  );
  assert.deepEqual(
    rows.map((row) => row.announced),
    [false, false, true, true]
  );
});

test("未下发不显示假时间", () => {
  const rows = dispatchRows(fact([pending(2)]));

  assert.equal(rows[0].announcedAt, null);
  assert.equal(dispatchStatusText(rows[0]), "未下发");
});

test("汇总按已下发计数，空事实不炸", () => {
  assert.deepEqual(dispatchSummary(dispatchRows(fact([delivered(3), pending(9)]))), {
    total: 2,
    delivered: 1,
    pending: 1,
  });
  assert.deepEqual(dispatchSummary(dispatchRows(null)), {
    total: 0,
    delivered: 0,
    pending: 0,
  });
});

test("版本号只从 prompt_version 来", () => {
  const contest = {
    prompt_version: 2,
    created_at: "2026-11-24T09:00:00+08:00",
    prompt: "# 提示词",
  } as Contest;

  assert.deepEqual(promptMeta(contest), {
    version: "v2",
    createdAt: "2026-11-24T09:00:00+08:00",
  });
  // 老赛事还没补绑：没有版本就没有，不编一个 v0
  assert.deepEqual(promptMeta({} as Contest), { version: null, createdAt: null });
  assert.deepEqual(promptMeta(null), { version: null, createdAt: null });
});
