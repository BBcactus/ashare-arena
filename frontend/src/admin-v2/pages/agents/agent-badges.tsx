/**
 * Agent 列表 / 概览共用的状态徽标。
 *
 * 存活（online / idle / offline）与生命周期（active / paused / disabled）是两组语义，
 * 分开渲染：存活用 StatusBadge tone 映射，生命周期暂停 / 停用叠加在存活旁边。
 */
import {
  StatusBadge,
  type StatusTone,
} from "../../ui/status-badge";
import { AGENT_DELETED_LABEL, AGENT_STATUS_LABEL, LIVENESS_LABEL, labelOf } from "@/lib/labels";
import { formatDate } from "@/lib/format";

const LIVENESS_TONE: Readonly<Record<string, StatusTone>> = {
  online: "success",
  idle: "info",
  offline: "neutral",
};

const AGENT_STATUS_TONE: Readonly<Record<string, StatusTone>> = {
  active: "success",
  paused: "warning",
  disabled: "neutral",
};

export function LivenessBadge({ liveness }: { readonly liveness: string }) {
  return (
    <StatusBadge tone={LIVENESS_TONE[liveness] ?? "neutral"}>
      {labelOf(LIVENESS_LABEL, liveness)}
    </StatusBadge>
  );
}

export function AgentLifecycleBadge({
  status,
  deletedAt,
}: {
  readonly status: string;
  readonly deletedAt?: string | null;
}) {
  if (deletedAt) {
    return (
      <span title={`删除于 ${formatDate(deletedAt)}`} className="text-muted-foreground">
        <StatusBadge tone="neutral" className="line-through">
          {AGENT_DELETED_LABEL}
        </StatusBadge>
      </span>
    );
  }
  if (status === "active") return null;
  return (
    <StatusBadge tone={AGENT_STATUS_TONE[status] ?? "neutral"}>
      {labelOf(AGENT_STATUS_LABEL, status)}
    </StatusBadge>
  );
}

/** 自动档位徽标：已退役，仅展示（title 写明不再约束下单）。 */
export function AgentAutoLevelNote({
  autoLevel,
  hint,
}: {
  readonly autoLevel: string;
  readonly hint: string;
}) {
  return (
    <span title={hint} className="whitespace-nowrap text-xs text-muted-foreground">
      {autoLevel} · 已退役
    </span>
  );
}
