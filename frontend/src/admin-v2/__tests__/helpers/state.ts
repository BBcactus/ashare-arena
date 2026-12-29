/**
 * admin-v2 SSR 测试脚手架的进程内共享状态。
 *
 * 为什么挂在 `globalThis`：`@tanstack/react-query` 的假 query 模块是独立加载的
 * 模块（data URL），不能 import 测试 helper 自身；测试文件写、假模块读，只能经
 * 同一 realm 的 `globalThis`。`node --test` 每个测试文件独立进程，不会串文件；
 * 同一文件内 `renderSsr` 默认每次清空 `queries`，避免上一条用例的配置漏给下一条。
 */
export interface SsrHookState {
  /** 假 query 结果：key 为 `queryKeyId(queryKey)` 的 JSON 字符串。 */
  queries: Record<string, unknown>;
  /** `stubSsrModule()` 注册的模块桩：specifier → data URL。 */
  modules: Record<string, string>;
}

const STATE_KEY = "__adminV2Ssr";

export function getSsrState(): SsrHookState {
  const holder = globalThis as Record<string, unknown>;
  const existing = holder[STATE_KEY] as SsrHookState | undefined;
  if (existing) return existing;
  const created: SsrHookState = { queries: {}, modules: {} };
  holder[STATE_KEY] = created;
  return created;
}
