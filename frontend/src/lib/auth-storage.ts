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
  logout: () => void;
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

export const useAuthStore = create<AuthState>((set) => ({
  token: initial,
  setToken: (token) =>
    set(() => {
      writeStored(token);
      return { token };
    }),
  logout: () => {
    writeStored(null);
    set({ token: null });
  },
}));

/** api.ts 在发请求前读这个值（不走 React hooks）。 */
export function currentToken(): string | null {
  return useAuthStore.getState().token;
}
