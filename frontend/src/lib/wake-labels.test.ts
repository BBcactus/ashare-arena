/**
 * 静默期补看说明的两个分支（订阅详情「投递记录」展开后的那行字）。
 *
 * 为什么要钉：这两句话是用户唯一能看出「这条未读到底被带出去没有」的地方。
 * `backlog_delivered_at` 为 null 时说成「已补看」就是骗人（没送到），
 * 反过来把已送达的写成「待补看」会让用户重复追问。文案本身也钉住。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { quietBacklogDeliveryLabel } from "./quiet-backlog-label.ts";

const stamp = (value: string) => `T(${value})`;

test("已补看：带上补看时刻", () => {
  assert.equal(
    quietBacklogDeliveryLabel("2026-12-16T08:10:04+08:00", stamp),
    "静默期跳过 · 已在 T(2026-12-16T08:10:04+08:00) 随唤醒补看",
  );
});

test("待补看：null 与 undefined 都落到「下一次普通唤醒」", () => {
  const expected = "静默期未读 · 待静默结束后的下一次普通唤醒补看";
  assert.equal(quietBacklogDeliveryLabel(null, stamp), expected);
  assert.equal(quietBacklogDeliveryLabel(undefined, stamp), expected);
});

test("空字符串按未补看处理，不渲染出空时间", () => {
  assert.equal(
    quietBacklogDeliveryLabel("", stamp),
    "静默期未读 · 待静默结束后的下一次普通唤醒补看",
  );
});
