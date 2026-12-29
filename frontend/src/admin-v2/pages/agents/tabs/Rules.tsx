import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  listAdminAgentDisciplines,
  listAdminAgentRules,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  CONFIRMATION_LABEL,
  DISCIPLINE_CATEGORY_LABEL,
  DISCIPLINE_KIND_LABEL,
  SCENE_LABEL,
  type DisciplineItem,
  type DisciplinePreparationFailure,
} from "@/lib/disciplines";
import { disciplineStanding, formatDisciplineSummary } from "@/lib/discipline-status";
import { formatBeijingTime } from "@/lib/time";
import { describeRule, type TradeRule } from "@/lib/trade-rule-format";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { ErrorState, UpdatingNotice } from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";

const RULES_STALE_MS = 30_000;

/** 复核状态口径（备份在页面内，避免依赖旧 admin 组件）。 */
const DISCIPLINE_CHECK_STATUS_LABEL: Record<string, string> = {
  hit: "命中",
  complete_no_hit: "完整无命中",
  unknown: "资料不足",
};

function disciplineSourceLabel(source: string): string {
  if (source === "owner") return "用户设置";
  if (source === "review") return "复盘提出";
  return "Agent 自设";
}

function disciplineRecordLine(item: DisciplineItem): string {
  return [
    disciplineSourceLabel(item.source),
    item.source_ref,
    DISCIPLINE_CATEGORY_LABEL[item.category] ?? item.category_label ?? item.category,
    CONFIRMATION_LABEL[item.confirmation_level] ?? item.confirmation_label,
    `置信度 ${Math.round((item.confidence ?? 1) * 100)}%`,
    `v${item.version}`,
  ]
    .filter((part): part is string => typeof part === "string" && part.trim() !== "")
    .join(" · ");
}

function disciplineScopeLine(item: DisciplineItem): string {
  const scenes =
    item.scene_labels && item.scene_labels.length > 0
      ? item.scene_labels.join("、")
      : Object.values(SCENE_LABEL).join("、");
  const parts: string[] = [`作用范围 ${scenes}`];
  for (const [key, value] of Object.entries(item.scope ?? {})) {
    if (value === undefined || value === null || String(value) === "") continue;
    parts.push(`${key}=${value}`);
  }
  if (item.expires_on) parts.push(`到期 ${item.expires_on}`);
  if (item.invalid_when) parts.push(`失效：${item.invalid_when}`);
  return parts.join(" · ");
}

function disciplineReviewLine(item: DisciplineItem): string {
  const check = item.recent_checks?.[0];
  if (check) {
    const prefix =
      check.automatic || check.trigger === "automatic"
        ? "自动 · "
        : check.trigger === "manual"
          ? "手动 · "
          : "";
    const statusLabel =
      DISCIPLINE_CHECK_STATUS_LABEL[check.status ?? ""] ?? check.status ?? "—";
    const gap = check.gap ? `（${check.gap}）` : "";
    return `${prefix}${formatBeijingTime(check.checked_at, { date: true, fallback: "—" })} · ${check.code ?? "—"} · ${statusLabel}${gap}`;
  }
  const preparation = item.recent_preparations?.[0];
  if (preparation) {
    const scene = preparation.scene ?? "";
    return `${preparation.automatic ? "自动注入" : "手动准备"} · ${formatBeijingTime(preparation.prepared_at, { date: true, fallback: "—" })} · ${SCENE_LABEL[scene] ?? (scene || "—")}`;
  }
  return "—";
}

function disciplineFailureMessage(failure: DisciplinePreparationFailure): string {
  const scene = failure.scene ?? "";
  return `最近自动准备失败：${formatBeijingTime(failure.prepared_at, { date: true, fallback: "—" })} · ${SCENE_LABEL[scene] ?? (scene || "—")} · ${failure.error_type}`;
}

function standingTone(key: string): "success" | "info" | "warning" | "danger" | "neutral" {
  switch (key) {
    case "constraint":
      return "success";
    case "auto_check":
      return "info";
    case "pending_suggestion":
    case "pending_constraint":
      return "warning";
    case "constraint_rule_missing":
      return "danger";
    default:
      return "neutral";
  }
}

function RuleReferenceCell({ item }: { readonly item: DisciplineItem }) {
  if (item.rule_missing) {
    return <span className="text-xs text-destructive">规则缺失</span>;
  }
  if (!item.rule) return <span className="text-muted-foreground">—</span>;
  const text = [item.rule.label, describeRule(item.rule)]
    .filter((part) => typeof part === "string" && part.trim() !== "")
    .join(" · ");
  return (
    <span className="text-xs">
      {text}
      {item.rule.enabled ? "" : "（已停用）"}
    </span>
  );
}

function EvidenceCell({ item }: { readonly item: DisciplineItem }) {
  const evidence = item.evidence ?? [];
  const refs = item.evidence_refs ?? [];
  const counterexamples = item.counterexamples ?? [];
  const first = counterexamples[0];
  return (
    <div className="space-y-0.5 text-xs">
      <div>
        证据 {evidence.length} 条
        {refs.length > 0 ? ` · 运行引用 ${refs.length}` : ""}
      </div>
      {counterexamples.length > 0 ? (
        <>
          <div className="text-destructive">反例 {counterexamples.length} 条</div>
          {first ? (
            <div className="line-clamp-2 text-muted-foreground">{first}</div>
          ) : null}
        </>
      ) : null}
    </div>
  );
}

const RULE_COLUMNS: readonly DataTableColumn<TradeRule>[] = [
  {
    id: "type",
    header: "类型",
    cell: (rule) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {rule.label || rule.rule_type}
      </span>
    ),
  },
  {
    id: "rule",
    header: "规则",
    cell: (rule) => <span className="text-sm">{describeRule(rule)}</span>,
  },
  {
    id: "note",
    header: "备注",
    cell: (rule) =>
      rule.note ? (
        <span className="text-xs text-muted-foreground">{rule.note}</span>
      ) : (
        <span className="text-muted-foreground">—</span>
      ),
  },
  {
    id: "status",
    header: "状态",
    align: "right",
    cell: (rule) => (
      <StatusBadge tone={rule.enabled ? "success" : "neutral"}>
        {rule.enabled ? "生效" : "已停用"}
      </StatusBadge>
    ),
  },
];

const DISCIPLINE_COLUMNS: readonly DataTableColumn<DisciplineItem>[] = [
  {
    id: "kind",
    header: "类型",
    cell: (item) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        {DISCIPLINE_KIND_LABEL[item.kind] ?? item.kind_label ?? item.kind}
      </span>
    ),
  },
  {
    id: "record",
    header: "记录",
    cell: (item) => (
      <div className="min-w-0 space-y-0.5">
        <div className="text-sm font-medium">{item.title}</div>
        <div className="break-words text-xs text-muted-foreground">
          {disciplineRecordLine(item)}
        </div>
        {item.reason ? (
          <div className="break-words text-xs text-foreground">{item.reason}</div>
        ) : null}
        <div className="break-words text-xs text-muted-foreground">
          {disciplineScopeLine(item)}
        </div>
      </div>
    ),
  },
  {
    id: "rule",
    header: "引用规则",
    cell: (item) => <RuleReferenceCell item={item} />,
  },
  {
    id: "evidence",
    header: "证据与反例",
    cell: (item) => <EvidenceCell item={item} />,
  },
  {
    id: "review",
    header: "最近复核",
    cell: (item) => (
      <span className="text-xs tabular-nums text-muted-foreground">
        {disciplineReviewLine(item)}
      </span>
    ),
  },
  {
    id: "standing",
    header: "状态",
    align: "right",
    cell: (item) => {
      const standing = disciplineStanding(item);
      return <StatusBadge tone={standingTone(standing.key)}>{standing.label}</StatusBadge>;
    },
  },
];

function RulesCard({ agentId }: { readonly agentId: string }) {
  const query = useQuery({
    queryKey: qk.agents.tab(agentId, "rules"),
    queryFn: () => listAdminAgentRules(agentId),
    staleTime: RULES_STALE_MS,
    retry: false,
  });
  const payload = query.data;
  const rules = payload?.rules ?? [];
  const staleError = query.error && payload ? query.error : null;
  const updating = query.isFetching && Boolean(payload);

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          交易规则
          {payload && payload.count > 0 ? (
            <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
              {payload.enabled_count}/{payload.count} 生效
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {staleError ? (
          <>
            <ErrorState
              inline
              message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={() => {
                void query.refetch();
              }}
            />
            <StatusBadge tone="warning">非最新</StatusBadge>
          </>
        ) : null}
        {updating ? <UpdatingNotice /> : null}
        <DataTable<TradeRule>
          columns={RULE_COLUMNS}
          rows={rules}
          rowKey={(rule, index) => rule.id ?? `${rule.rule_type}-${index}`}
          isLoading={query.isLoading && !payload}
          error={payload ? undefined : (query.error ?? undefined)}
          isEmpty={Boolean(payload) && rules.length === 0}
          empty={{ message: "这个 agent 还没给自己立规则" }}
          onRetry={() => {
            void query.refetch();
          }}
          caption="交易规则"
          unit="条"
        />
      </CardContent>
    </Card>
  );
}

function DisciplinesCard({ agentId }: { readonly agentId: string }) {
  const query = useQuery({
    queryKey: qk.agents.tab(agentId, "disciplines"),
    queryFn: () => listAdminAgentDisciplines(agentId),
    staleTime: RULES_STALE_MS,
    retry: false,
  });
  const payload = query.data;
  const items = payload?.items ?? [];
  const staleError = query.error && payload ? query.error : null;
  const updating = query.isFetching && Boolean(payload);
  const failures = payload?.preparation_failures ?? [];
  const failure = failures[0];
  const failureText = failure
    ? `${disciplineFailureMessage(failure)}${failures.length > 1 ? ` · 共 ${failures.length} 次` : ""}`
    : null;

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          纪律与习惯
          {items.length > 0 ? (
            <span className="ml-1.5 text-xs font-normal text-muted-foreground">
              {formatDisciplineSummary(items)}
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {failureText ? <ErrorState inline message={failureText} /> : null}
        {staleError ? (
          <ErrorState
            inline
            message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
            requestId={asyncErrorRequestId(staleError)}
            onRetry={() => {
              void query.refetch();
            }}
          />
        ) : null}
        {updating ? <UpdatingNotice /> : null}
        <DataTable<DisciplineItem>
          columns={DISCIPLINE_COLUMNS}
          rows={items}
          rowKey={(item) => item.id}
          isLoading={query.isLoading && !payload}
          error={payload ? undefined : (query.error ?? undefined)}
          isEmpty={Boolean(payload) && items.length === 0}
          empty={{ message: "这个 agent 还没有纪律或习惯记录" }}
          onRetry={() => {
            void query.refetch();
          }}
          caption="纪律与习惯"
          unit="条"
        />
      </CardContent>
    </Card>
  );
}

export function RulesTab({ agentId }: { readonly agentId: string }) {
  return (
    <div className="space-y-4" data-slot="agent-rules-tab">
      <RulesCard agentId={agentId} />
      <DisciplinesCard agentId={agentId} />
    </div>
  );
}
