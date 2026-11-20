/**
 * 登录态的存储层：只依赖 zustand，**不 import api.ts**（api.ts 反向依赖这里拿 token 与 agent_id，
 * 拆开是为了避免循环依赖导致模块初始化顺序踩坑）。
 */
import { create } from "zustand";

const AUTH_KEY = "ashare.user.auth";

interface AuthState {
  token: string | null;
  agentId: number | null;
  setToken: (token: string | null) => void;
  setAgentId: (agentId: number | null) => void;
  logout: () => void;
}

function readStored(): { token: string | null; agentId: number | null } {
  try {
    const raw = window.localStorage.getItem(AUTH_KEY);
    if (!raw) return { token: null, agentId: null };
    const parsed = JSON.parse(raw) as { token?: string; agentId?: number };
    return { token: parsed.token ?? null, agentId: parsed.agentId ?? null };
  } catch {
    return { token: null, agentId: null };
  }
}

function writeStored(token: string | null, agentId: number | null) {
  try {
    if (!token) {
      window.localStorage.removeItem(AUTH_KEY);
      return;
    }
    window.localStorage.setItem(AUTH_KEY, JSON.stringify({ token, agentId }));
  } catch {
    /* 隐私模式写不进去就只活在内存里 */
  }
}

const initial = readStored();

export const useAuthStore = create<AuthState>((set) => ({
  token: initial.token,
  agentId: initial.agentId,
  setToken: (token) =>
    set((state) => {
      writeStored(token, token ? state.agentId : null);
      return { token, agentId: token ? state.agentId : null };
    }),
  setAgentId: (agentId) =>
    set((state) => {
      writeStored(state.token, agentId);
      return { agentId };
    }),
  logout: () => {
    writeStored(null, null);
    set({ token: null, agentId: null });
  },
}));

/** api.ts 在发请求前读这两个值（不走 React hooks）。 */
export function currentToken(): string | null {
  return useAuthStore.getState().token;
}

export function currentAgentId(): number | null {
  return useAuthStore.getState().agentId;
}
