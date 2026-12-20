/**
 * admin-v2 测试脚手架公共出口：静态 import 本文件即注册 SSR 解析钩子。
 */
export { renderSsr, type RenderSsrOptions } from "./render.ts";
export {
  clearSsrQueries,
  query,
  queryKeyId,
  setSsrQueries,
  setSsrQuery,
  type QueryStubResult,
} from "./query-stub.ts";
export { clearSsrModuleStubs, stubSsrModule } from "./ssr-hooks.ts";
