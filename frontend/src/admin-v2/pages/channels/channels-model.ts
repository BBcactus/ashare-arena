/**
 * 渠道连接页（`/admin-v2/channels`，T3.2 / item 610，parity #18）的纯逻辑与文案。
 *
 * 只放常量映射、校验与追踪不到的纯函数：页面与子组件共用，单测直接覆盖。
 * 文案 / 标签逐字沿用旧 `AdminChannelsPage.tsx`（parity #18），
 * 仅按 v2 规范把 `title` 换成可见原因 + `StatusBadge`。
 */
import type {
  AdminChannelApp,
  AdminChannelAppTestResult,
  AdminChannelAppWriteBody,
  AdminChannelBinding,
  AdminChannelDelivery,
  AdminChannelIdentity,
  ChannelAppSource,
  ChannelAppState,
  ChannelCredentialField,
  ChannelDeliveryStatus,
} from "@/lib/admin-api";
import type { StatusTone } from "../../ui/status-badge";

export type ChannelTab = "bindings" | "identities" | "deliveries";

/** 分页列表响应（与 `fetchAdminChannel{Bindings,Identities,Deliveries}` 结构同构，测试可直接造）。 */
export interface ChannelPaged<T> {
  readonly items: readonly T[];
  readonly pagination?: {
    readonly page: number;
    readonly page_size: number;
    readonly total: number;
    readonly total_pages: number;
  };
  readonly count?: number;
  readonly truncated?: boolean;
}

export const CHANNEL_DEFAULT_TAB: ChannelTab = "bindings";

export const CHANNEL_TABS: readonly {
  readonly value: ChannelTab;
  readonly label: string;
}[] = [
  { value: "bindings", label: "会话绑定" },
  { value: "identities", label: "外部身份" },
  { value: "deliveries", label: "投递" },
];

/** `?tab=` 解析：只认三个已知值，其余（缺省/非法）回落会话绑定。 */
export function resolveChannelTab(raw: string | undefined): ChannelTab {
  return raw === "bindings" || raw === "identities" || raw === "deliveries"
    ? raw
    : CHANNEL_DEFAULT_TAB;
}

export const CHANNEL_PAGE_SIZE = 20;

/** 通知/渠道轮询 15–30s（设计文档 §5.2），与 `LastUpdated` 过期阈值（2×）同源。 */
export const CHANNEL_POLL_INTERVAL_MS = 30_000;

/** 投递 tab 的 URL 受控筛选键（`?provider=&status=`）。 */
export const CHANNEL_DELIVERY_FILTER_KEYS = ["provider", "status"] as const;

export const CHANNEL_PERMISSIONS = {
  read: "notification:notification:read",
  write: "notification:notification:write",
  apps: "notification:*",
} as const;

export const CHANNEL_SOURCE_LABEL: Record<ChannelAppSource, string> = {
  env: "来自 .env",
  database: "已入库",
  none: "未配置",
};

export const CHANNEL_STATE_LABEL: Record<ChannelAppState, string> = {
  unconfigured: "未配置",
  configured: "已配置",
  enabled: "已启用",
};

export const TARGET_KIND_LABEL: Record<string, string> = {
  agent: "Agent",
  room: "群房间",
  user: "用户",
};

export const DIRECTION_LABEL: Record<string, string> = {
  inbound: "只接收",
  outbound: "只发送",
  both: "双向",
};

export const REPLY_MODE_LABEL: Record<string, string> = {
  mirror: "镜像回复",
  mention_only: "仅被 @ 时",
  off: "不回复",
};

export const IDENTITY_SOURCE_LABEL: Record<string, string> = {
  manual: "手工",
  code: "配对码",
  inbound: "入站",
};

export const DELIVERY_STATUS_LABEL: Record<ChannelDeliveryStatus, string> = {
  produced: "待调度",
  delivered: "待投递",
  claimed: "投递中",
  consumed: "已消费",
  acked: "已送达",
  skipped: "已跳过",
  failed: "失败",
};

export const GATE_LABEL: Record<string, string> = {
  binding_disabled: "绑定停用",
  binding_off: "不回复",
  mention_only: "未被 @",
};

export const DELIVERY_PROVIDER_OPTIONS = [
  { value: "", label: "全部渠道" },
  { value: "feishu", label: "飞书" },
  { value: "wecom", label: "企微" },
] as const;

export type DeliveryProviderFilter =
  (typeof DELIVERY_PROVIDER_OPTIONS)[number]["value"];

export const DELIVERY_STATUS_OPTIONS = [
  { value: "", label: "全部状态" },
  { value: "delivered", label: "待投递" },
  { value: "acked", label: "已送达" },
  { value: "skipped", label: "已跳过" },
  { value: "failed", label: "失败" },
] as const;

export type DeliveryStatusFilter =
  (typeof DELIVERY_STATUS_OPTIONS)[number]["value"];

/**
 * 筛选值白名单化：手改 URL 的未知 `provider=` / `status=` 不回传后端（后端会 422），
 * 统一回落「全部」，页面不会因为坏书签停在错误态。
 */
export function normalizeDeliveryProvider(
  raw: string | undefined | null,
): DeliveryProviderFilter {
  const value = raw?.trim() ?? "";
  return DELIVERY_PROVIDER_OPTIONS.some((option) => option.value === value)
    ? (value as DeliveryProviderFilter)
    : "";
}

export function normalizeDeliveryStatus(
  raw: string | undefined | null,
): DeliveryStatusFilter {
  const value = raw?.trim() ?? "";
  return DELIVERY_STATUS_OPTIONS.some((option) => option.value === value)
    ? (value as DeliveryStatusFilter)
    : "";
}

/** 只截前 `length` 位展示长 id（旧页同款）；再长也不改值本身。 */
export function shortId(value: string, length = 8): string {
  return value.length > length ? value.slice(0, length) : value;
}

/** 闸门原因（skipped）与最后一次失败原因，二者只可能有一个有值。 */
export function deliveryReason(
  row: Pick<AdminChannelDelivery, "gate" | "last_error">,
): string | null {
  if (row.gate) return GATE_LABEL[row.gate] ?? row.gate;
  return row.last_error ?? null;
}

export function deliveryStatusTone(
  status: ChannelDeliveryStatus,
): StatusTone {
  switch (status) {
    case "failed":
      return "danger";
    case "acked":
      return "success";
    case "claimed":
      return "running";
    case "delivered":
    case "consumed":
      return "info";
    case "produced":
    case "skipped":
    default:
      return "neutral";
  }
}

export function channelSourceTone(source: ChannelAppSource): StatusTone {
  switch (source) {
    case "database":
      return "success";
    case "env":
      return "info";
    case "none":
    default:
      return "neutral";
  }
}

export function channelStateTone(state: ChannelAppState): StatusTone {
  switch (state) {
    case "enabled":
      return "success";
    case "configured":
      return "info";
    case "unconfigured":
    default:
      return "neutral";
  }
}

export function bindingExternalLabel(
  row: Pick<AdminChannelBinding, "external_name" | "external_id">,
): string {
  return row.external_name || row.external_id;
}

export function identityExternalLabel(
  row: Pick<AdminChannelIdentity, "external_name" | "external_user_id">,
): string {
  return row.external_name || row.external_user_id;
}

/** 缺少的必填凭据字段中文名（旧页同款）。 */
export function missingCredentialLabels(app: Pick<AdminChannelApp, "credential_fields">): string[] {
  return app.credential_fields
    .filter((field) => field.required && !field.present)
    .map((field) => field.label);
}

/**
 * 只提交用户真填了的字段：留空 = 不修改（后端对密文缺省/空串都保留旧值）。
 * 明文只存在于当前输入草稿里，随请求发出即丢，不回填进任何缓存/URL。
 */
export function buildCredentialChanges(
  draft: Readonly<Record<string, string>>,
): AdminChannelAppWriteBody {
  const changes: AdminChannelAppWriteBody = {};
  for (const [name, value] of Object.entries(draft)) {
    const trimmed = value.trim();
    if (trimmed) Object.assign(changes, { [name]: trimmed });
  }
  return changes;
}

/**
 * env 来源时库里没有旧值，少填必填项会写出一行缺凭据的库记录、把 env 顶掉。
 */
export function isEnvIncomplete(
  app: Pick<AdminChannelApp, "source" | "credential_fields">,
  draft: Readonly<Record<string, string>>,
): boolean {
  return (
    app.source === "env" &&
    app.credential_fields
      .filter((field) => field.required)
      .some((field) => !(draft[field.name] ?? "").trim())
  );
}

export function credentialDraftDirty(
  draft: Readonly<Record<string, string>>,
): boolean {
  return Object.values(draft).some((value) => value.length > 0);
}

export function credentialFieldPlaceholder(
  field: ChannelCredentialField,
  app: Pick<AdminChannelApp, "source">,
): string {
  if (field.present) {
    if (field.secret) return "已设置，留空不修改";
    return app.source === "database"
      ? "留空不修改（当前值已掩码）"
      : "填写以覆盖 .env 里的值";
  }
  return `填写 ${field.label}`;
}

export const CHANNEL_CREDENTIAL_SHEET_DESCRIPTION =
  "凭据只写不回读：留空表示不修改，已保存的密钥不会回显。";

export const CHANNEL_PROVIDER_READONLY_HINT =
  "只读：平台凭据写入需要 notification:* 权限";

export const CHANNEL_IDENTITY_READONLY_HINT =
  "只读：信任与解除身份映射需要 notification:notification:write 权限";

export const CHANNEL_DELIVERY_READONLY_HINT =
  "只读：重投投递需要 notification:notification:write 权限";

export const CHANNEL_ENV_INCOMPLETE_HINT =
  "当前凭据来自 .env，写库后以库为准：必填项要一起填全，或点「导入到界面」整体迁移";

export const CHANNEL_INTERNAL_CALLBACK_HINT =
  "内网地址，IM 平台回调不进来；先配 PUBLIC_BASE_URL";

export interface ProviderGate {
  readonly canManageApps: boolean;
  readonly pending: boolean;
}

/** 启停开关禁用原因（可见文本；禁止只靠 `title` 解释）。 */
export function toggleDisabledReason(
  app: Pick<AdminChannelApp, "source">,
  gate: ProviderGate,
): string | null {
  if (!gate.canManageApps) return CHANNEL_PROVIDER_READONLY_HINT;
  if (app.source !== "database") {
    return "凭据入库后才能启停（先把 .env 导入或直接编辑凭据）";
  }
  if (gate.pending) return "保存中…";
  return null;
}

/** 测试连接按钮禁用原因（可见文本）。 */
export function testDisabledReason(
  app: Pick<AdminChannelApp, "configured">,
  gate: ProviderGate,
): string | null {
  if (!gate.canManageApps) return CHANNEL_PROVIDER_READONLY_HINT;
  if (!app.configured) return "先补全必填凭据才能测试连接";
  // pending 时按钮文案切「测试中…」，已在原地可见，不再重复一句。
  return null;
}

/** 测试连接成功 toast（旧页逐字保留）。 */
export function testConnectionSuccessToast(
  label: string,
  result: Pick<AdminChannelAppTestResult, "latency_ms">,
): string {
  return `${label}连接正常${result.latency_ms == null ? "" : ` · ${result.latency_ms} ms`}`;
}

/** 解除身份映射确认框影响面（旧页逐字保留）。 */
export function unlinkIdentityImpact(
  row: Pick<AdminChannelIdentity, "external_name" | "external_user_id">,
): string {
  return `${identityExternalLabel(row)} 之后发的消息会被拒收，直到重新配对。会话绑定不受影响。`;
}
