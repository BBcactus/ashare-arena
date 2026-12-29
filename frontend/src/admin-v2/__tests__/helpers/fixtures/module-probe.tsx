import { adminMeQueryOptions } from "@/lib/admin-api";

/**
 * 模块桩自测探针：正常解析会加载真实 `@/lib/admin-api`（携带 api 客户端依赖）；
 * 测试用 `stubSsrModule("@/lib/admin-api", …)` 换成最小桩后渲染本组件。
 */
export function ModuleProbe() {
  return (
    <div data-testid="module-probe">{adminMeQueryOptions.queryKey.join(":")}</div>
  );
}
