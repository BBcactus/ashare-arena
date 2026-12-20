import type { ComponentType } from "react";
import type { AdminRouteName } from "./routes";

export interface AdminPageModule {
  default: ComponentType;
}

export type AdminPageLoader = () => Promise<AdminPageModule>;

/**
 * 页面加载器注册表。T0.1 为空表；每个页面 PR 只加自己那一行，例如：
 *   "accounts": () => import("./pages/accounts/AccountsPage"),
 * 同时把 `routes.tsx` 中该页的 `implemented` 改为 `true`。
 */
export const ADMIN_PAGE_REGISTRY: Readonly<
  Partial<Record<AdminRouteName, AdminPageLoader>>
> = {};

export async function loadAdminPage(name: AdminRouteName): Promise<AdminPageModule> {
  const loader = ADMIN_PAGE_REGISTRY[name];
  if (!loader) throw new Error(`admin-v2 页面尚未注册：${name}`);
  return loader();
}
