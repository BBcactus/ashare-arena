/**
 * 数据接口端点「启用 / 暂停」确认文案与请求体（纯函数）。
 *
 * 开关改的是 `collection.<端点>.enabled`，打开即时生效、不需要重启；
 * 覆盖默认值时明确告诉管理员可在配置中心历史回滚，避免误以为默认值被永久改掉。
 */
import type { AdminDatasourceItem } from "./admin-api";

export interface DatasourceTogglePlan {
  enabling: boolean;
  actionLabel: "启用" | "暂停";
  confirmLabel: "确认启用" | "确认暂停";
  name: string;
  title: string;
  currentLabel: string;
  nextLabel: string;
  defaultLabel: string;
  consequence: string;
  successToast: string;
  failurePrefix: string;
  request: {
    params: { enabled: boolean };
    old: { enabled: boolean | null };
  };
}

type ToggleTarget = Pick<
  AdminDatasourceItem,
  "id" | "kind" | "description" | "effective" | "defaults" | "stored"
>;

export function planDatasourceToggle(item: ToggleTarget): DatasourceTogglePlan {
  const enabling = !item.effective.enabled;
  const name = item.kind || item.description || item.id;
  const defaultEnabled = Boolean(item.defaults.enabled);
  const defaultLabel = defaultEnabled ? "默认开" : "默认关";
  const overrideNote =
    enabling && !defaultEnabled
      ? "该项默认关闭，启用后会覆盖默认值（可在配置中心历史中回滚）。"
      : !enabling && defaultEnabled
        ? "该项默认开启，暂停后会覆盖默认值（可在配置中心历史中回滚）。"
        : "";
  const consequence = enabling
    ? `保存后立即生效，无需重启；未到采集时点不会立刻抓数。${overrideNote}`
    : `暂停后调度会跳过该端点，正在执行的一轮会跑完。${overrideNote}`;
  const actionLabel = enabling ? "启用" : "暂停";
  return {
    enabling,
    actionLabel,
    confirmLabel: enabling ? "确认启用" : "确认暂停",
    name,
    title: `${actionLabel}「${name}」？`,
    currentLabel: enabling ? "已暂停" : "已启用",
    nextLabel: enabling ? "已启用" : "已暂停",
    defaultLabel,
    consequence,
    successToast: enabling
      ? `已启用「${name}」，立即生效`
      : `已暂停「${name}」，后续调度跳过该端点`,
    failurePrefix: `${actionLabel}失败`,
    request: {
      params: { enabled: enabling },
      old: {
        enabled: typeof item.stored.enabled === "boolean" ? item.stored.enabled : null,
      },
    },
  };
}
