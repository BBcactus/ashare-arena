/**
 * 一句话选股的动态分组（design §7.1：P0 不落服务端，zustand + localStorage）。
 *
 * 只存「组」的定义（标题/条件/查询 DSL），**不存结果**：结果是引擎按 DSL 现算的，
 * 存下来第二天就会用旧 `as_of` 冒充今天的数据。重新查询 = 重新发 `screen/query`。
 */
import { create } from "zustand";

import { newUuid } from "@/lib/uuid";
import type { ScreenGroup, ScreenQueryDsl } from "@/lib/screen-types";

const GROUPS_KEY = "ashare.screen.groups";
/** 本地只留最近 20 组；更早的选股请求仍在服务端 `screen_request` 表里可查。 */
const MAX_GROUPS = 20;

interface ScreenGroupsState {
  groups: ScreenGroup[];
  add: (input: Omit<ScreenGroup, "id" | "created_at">) => ScreenGroup;
  remove: (id: string) => void;
  updateQuery: (id: string, query: ScreenQueryDsl) => void;
  clear: () => void;
}

function readStored(): ScreenGroup[] {
  try {
    const raw = window.localStorage.getItem(GROUPS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter(
        (group): group is ScreenGroup =>
          Boolean(group) &&
          typeof (group as ScreenGroup).id === "string" &&
          typeof (group as ScreenGroup).title === "string" &&
          Boolean((group as ScreenGroup).query),
      )
      .slice(0, MAX_GROUPS);
  } catch {
    /* 隐私模式 / 脏数据：退化成空列表，不影响当次使用 */
    return [];
  }
}

function writeStored(groups: ScreenGroup[]) {
  try {
    window.localStorage.setItem(GROUPS_KEY, JSON.stringify(groups));
  } catch {
    /* 写不进去就只活在内存里 */
  }
}

const initial = readStored();

export const useScreenGroups = create<ScreenGroupsState>((set, get) => ({
  groups: initial,
  add: (input) => {
    const group: ScreenGroup = {
      ...input,
      id: newUuid(),
      created_at: new Date().toISOString(),
    };
    // 新组在前：最近一次选股就是用户最关心的。
    const groups = [group, ...get().groups].slice(0, MAX_GROUPS);
    writeStored(groups);
    set({ groups });
    return group;
  },
  remove: (id) => {
    const groups = get().groups.filter((group) => group.id !== id);
    writeStored(groups);
    set({ groups });
  },
  updateQuery: (id, query) => {
    const groups = get().groups.map((group) =>
      group.id === id ? { ...group, query } : group,
    );
    writeStored(groups);
    set({ groups });
  },
  clear: () => {
    writeStored([]);
    set({ groups: [] });
  },
}));
