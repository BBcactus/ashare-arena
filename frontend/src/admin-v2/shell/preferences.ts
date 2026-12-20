/**
 * AdminShell 的本地偏好（侧栏折叠 / 主题），T0.2。
 *
 * 持久化键固定为 `admin-v2:sidebar` 与 `admin-v2:theme`（见 docs/design/admin-console-redesign.md §3）。
 * 读写函数都接受可注入的 storage / classList 目标，SSR（无 window/document）与单测不依赖全局对象。
 */

export const ADMIN_SIDEBAR_STORAGE_KEY = "admin-v2:sidebar";
export const ADMIN_THEME_STORAGE_KEY = "admin-v2:theme";

export type AdminTheme = "light" | "dark";

export interface PreferenceStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface ThemeClassTarget {
  classList: {
    toggle(token: string, force?: boolean): boolean;
  };
}

function browserStorage(): PreferenceStorage | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage ?? null;
  } catch {
    return null;
  }
}

/** 侧栏是否折叠：只有明确存过 `collapsed` 才折叠，其它（缺省、非法值、读失败）一律展开。 */
export function readStoredSidebarCollapsed(
  storage: PreferenceStorage | null = browserStorage(),
): boolean {
  try {
    return storage?.getItem(ADMIN_SIDEBAR_STORAGE_KEY) === "collapsed";
  } catch {
    return false;
  }
}

export function writeStoredSidebarCollapsed(
  collapsed: boolean,
  storage: PreferenceStorage | null = browserStorage(),
): void {
  try {
    storage?.setItem(ADMIN_SIDEBAR_STORAGE_KEY, collapsed ? "collapsed" : "expanded");
  } catch {
    // 隐私模式 / 存储配额满时忽略，偏好退回会话内状态
  }
}

function systemPrefersDark(
  query = "(prefers-color-scheme: dark)",
): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  try {
    return window.matchMedia(query).matches;
  } catch {
    return false;
  }
}

/** 主题：存过的 `light` / `dark` 优先，没有或非法时跟随系统 `prefers-color-scheme`。 */
export function readStoredTheme(
  storage: PreferenceStorage | null = browserStorage(),
  prefersDark: boolean = systemPrefersDark(),
): AdminTheme {
  try {
    const stored = storage?.getItem(ADMIN_THEME_STORAGE_KEY);
    if (stored === "dark" || stored === "light") return stored;
  } catch {
    // 读失败退回系统偏好
  }
  return prefersDark ? "dark" : "light";
}

export function writeStoredTheme(
  theme: AdminTheme,
  storage: PreferenceStorage | null = browserStorage(),
): void {
  try {
    storage?.setItem(ADMIN_THEME_STORAGE_KEY, theme);
  } catch {
    // 同侧栏偏好：写失败不阻断主题切换
  }
}

/** 把主题写到 `<html>`：`document.documentElement.classList.toggle("dark", …)`（tailwind `darkMode: "class"`）。 */
export function applyThemeToDocument(
  theme: AdminTheme,
  target?: ThemeClassTarget,
): void {
  const root = target ?? (typeof document !== "undefined" ? document.documentElement : null);
  root?.classList.toggle("dark", theme === "dark");
}
