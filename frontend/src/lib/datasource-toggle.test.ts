/**
 * 数据接口开关：启用/暂停的确认文案、默认值覆盖提示与请求体。
 * 不改默认值、不发请求，只验证计划函数。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { planDatasourceToggle } from "./datasource-toggle.ts";
import type { AdminDatasourceItem } from "./admin-api";

function item(overrides: Partial<AdminDatasourceItem> = {}): AdminDatasourceItem {
  return {
    id: "auction_process",
    source: "sina",
    source_label: "新浪",
    kind: "竞价过程帧（09:15–09:25）",
    description: "逐帧虚拟匹配价/量 + 五档",
    url: null,
    schedule: "interval",
    schedule_label: "间隔",
    weekly: false,
    at: null,
    job_names: ["auction-process"],
    stored: {},
    effective: { enabled: false, interval_seconds: 20 },
    defaults: { enabled: false, interval_seconds: 20 },
    editable: ["enabled", "interval_seconds"],
    limits: {},
    config_keys: { enabled: "collection.auction_process.enabled" },
    note: null,
    health: {
      state: "never",
      job: null,
      jobs: ["auction-process"],
      started_at: null,
      finished_at: null,
      duration_ms: null,
      result: null,
      error: null,
      last_success_at: null,
    },
    ...overrides,
  };
}

test("默认关闭的竞价过程帧：启用确认说明默认关、打开即生效与可回滚", () => {
  const plan = planDatasourceToggle(item());
  assert.equal(plan.enabling, true);
  assert.equal(plan.actionLabel, "启用");
  assert.equal(plan.confirmLabel, "确认启用");
  assert.equal(plan.title, "启用「竞价过程帧（09:15–09:25）」？");
  assert.equal(plan.currentLabel, "已暂停");
  assert.equal(plan.nextLabel, "已启用");
  assert.equal(plan.defaultLabel, "默认关");
  assert.match(plan.consequence, /立即生效，无需重启/);
  assert.match(plan.consequence, /未到采集时点不会立刻抓数/);
  assert.match(plan.consequence, /默认关闭.*覆盖默认值.*回滚/);
  assert.equal(plan.successToast, "已启用「竞价过程帧（09:15–09:25）」，立即生效");
  assert.equal(plan.failurePrefix, "启用失败");
  assert.deepEqual(plan.request, {
    params: { enabled: true },
    old: { enabled: null },
  });
});

test("已启用且默认开启：暂停确认说明调度跳过与正在执行的一轮跑完，保留旧值", () => {
  const plan = planDatasourceToggle(
    item({
      id: "quote_snapshot",
      kind: "个股实时快照",
      stored: { enabled: true },
      effective: { enabled: true, interval_seconds: 5 },
      defaults: { enabled: true, interval_seconds: 5 },
    })
  );
  assert.equal(plan.enabling, false);
  assert.equal(plan.actionLabel, "暂停");
  assert.equal(plan.title, "暂停「个股实时快照」？");
  assert.equal(plan.currentLabel, "已启用");
  assert.equal(plan.nextLabel, "已暂停");
  assert.equal(plan.defaultLabel, "默认开");
  assert.match(plan.consequence, /调度会跳过该端点/);
  assert.match(plan.consequence, /正在执行的一轮会跑完/);
  assert.match(plan.consequence, /默认开启.*覆盖默认值.*回滚/);
  assert.equal(plan.failurePrefix, "暂停失败");
  assert.deepEqual(plan.request, {
    params: { enabled: false },
    old: { enabled: true },
  });
});

test("覆盖值不等于默认值时不再重复提「覆盖默认值」", () => {
  // 默认关，但已被启用：再暂停就是恢复默认，不算覆盖默认。
  const plan = planDatasourceToggle(
    item({
      stored: { enabled: true },
      effective: { enabled: true, interval_seconds: 20 },
    })
  );
  assert.equal(plan.enabling, false);
  assert.doesNotMatch(plan.consequence, /覆盖默认值/);
  assert.deepEqual(plan.request, {
    params: { enabled: false },
    old: { enabled: true },
  });
});
