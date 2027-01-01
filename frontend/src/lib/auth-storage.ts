/**
 * 登录态的存储层：只依赖 zustand，**不 import api.ts**（api.ts 反向依赖这里拿 token，
 * 拆开是为了避免循环依赖导致模块初始化顺序踩坑）。
 *
 * 这里只存「谁登录了」。**agent 作用域不是全局状态**：一次请求以哪个 agent 的身份发出，
 * 由调用方按「这条数据属于谁」显式声明（`api.ts` 的 `ApiOptions.agentId`），
 * 不再有「最近一次选中的 agent」这种隐式兜底——用户端页面的全局主体是**用户**。
 * 旧版本在同一个 key 里存过 `agentId` 字段，读的时候直接忽略（不写迁移脚本）。
 */
import { create } from "zustand";

const AUTH_KEY = "ashare.user.auth";

interface AuthState {
  token: string | null;
  setToken: (token: string | null) => void;
  /** 真登出：服务端撤销会话 + 清本地（用户点「退出登录」走这里）。 */
  logout: () => Promise<void>;
  /** 仅清本地（api.ts 判定会话不可救回时用；不发请求，避免和刷新链路互踩）。 */
  clearLocal: () => void;
}

function readStored(): string | null {
  try {
    const raw = window.localStorage.getItem(AUTH_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { token?: string };
    return parsed.token ?? null;
  } catch {
    return null;
  }
}

function writeStored(token: string | null) {
  try {
    if (!token) {
      window.localStorage.removeItem(AUTH_KEY);
      return;
    }
    window.localStorage.setItem(AUTH_KEY, JSON.stringify({ token }));
  } catch {
    /* 隐私模式写不进去就只活在内存里 */
  }
}

const initial = readStored();

/**
 * 登出走服务端（item 224）：`POST /auth/logout` 撤销当前刷新族（Cookie 里的 refresh
 * 一并作废），再清本地。`credentials:"include"` 保证 refresh Cookie 随请求上行——
 * access 已过期/已撤销时后端退到 Cookie 支路，登出仍能幂等完成。
 * 这里直接 `fetch` 而不是 import `api.ts`：api.ts 反向依赖本模块，绕开循环；
 * 且登出是「尽力而为」——服务端失败也必须清本地，不能把用户困在假登录态里。
 */
async function callServerLogout(token: string | null): Promise<void> {
  try {
    // 3s 上限：服务端再慢也不把用户按在「退出中」——超时后照常清本地，
    // 未撤销的族由短 access 自然过期 + 下次登录覆盖兜底。
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3000);
    try {
      await fetch("/api/v1/auth/logout", {
        method: "POST",
        credentials: "include",
        signal: controller.signal,
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: "{}",
      });
    } finally {
      clearTimeout(timer);
    }
  } catch {
    /* 断网/超时也要登得掉：本地清理照常，服务端留给过期兜底 */
  }
}

export const useAuthStore = create<AuthState>((set, get) => ({
  token: initial,
  setToken: (token) =>
    set(() => {
      writeStored(token);
      return { token };
    }),
  /** 只清本地（api.ts 在「刷新也救不回来」时用；服务端票已失效，无需再调）。 */
  clearLocal: () => {
    writeStored(null);
    set({ token: null });
  },
  /** 用户主动登出：先撤销服务端会话，再清本地。 */
  logout: async () => {
    const token = get().token;
    await callServerLogout(token);
    writeStored(null);
    set({ token: null });
  },
}));

/** api.ts 在发请求前读这个值（不走 React hooks）。 */
export function currentToken(): string | null {
  return useAuthStore.getState().token;
}
