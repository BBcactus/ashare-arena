import { useLocation } from "react-router";

import { ADMIN_V2_BASE, adminBaseFromPathname } from "../paths";

/**
 * 当前所在 admin base（`/admin` 或 `/admin-v2`）。
 *
 * 壳外独立页（登录/403/连接失败/错误兜底）与侧栏直接用它拼「回运行总览」「登录」等
 * 绝对链接；纯函数模型则从 pathname 自行推导，不依赖 React。
 */
export function useAdminBase(): string {
  const location = useLocation();
  return adminBaseFromPathname(location.pathname) ?? ADMIN_V2_BASE;
}
