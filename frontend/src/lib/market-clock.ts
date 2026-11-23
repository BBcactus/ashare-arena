/**
 * 行情时钟：盘后（15:05 之后 / 周末）不再轮询行情接口。
 *
 * 为什么要有这一层（item 117）：池子、日线、资金流、龙虎榜这些数据当天定格后就不再变，
 * 前端却按 3–10 秒无限轮询，等于「每次打开页面都在重新拉」。后端已改成定格后只读库，
 * 前端再把这些请求停掉，盘后打开一次页面就是一次读，不产生任何上游调用。
 *
 * 判断本身在 `@/lib/time.ts` 的 `isMarketLive`（时间出口），这里只负责「订阅 + 每 30 秒重算」：
 * 单个定时器给所有查询共用，不随组件数量增长。
 */
import { useSyncExternalStore } from "react";

import { isMarketLive } from "@/lib/time";

const RECHECK_MS = 30_000;

let live = isMarketLive();
let timer: ReturnType<typeof setInterval> | null = null;
const listeners = new Set<() => void>();

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  if (timer === null) {
    timer = setInterval(() => {
      const next = isMarketLive();
      if (next === live) return;
      live = next;
      for (const notify of listeners) notify();
    }, RECHECK_MS);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  };
}

/** 当前是否处于交易时段（09:15–15:05，交易日）。供 `refetchInterval` 用。 */
export function useMarketLive(): boolean {
  return useSyncExternalStore(subscribe, () => live, () => false);
}
