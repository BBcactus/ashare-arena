/**
 * 单个 agent 的事件订阅（agent 详情页「订阅」分区）。
 *
 * 默认订阅含 `market.*` / `schedule.*` 这类通配，是「唤醒太吵」的头号原因，
 * 所以通配单独高亮并可一键去掉；具体事件按后端 `available_types` 分组展示，
 * 不在前端另抄一份 catalog。
 *
 * 保存是**整条替换**：只编辑 on / 三个预算字段，`where`、`priority` 与
 * budget 里的其它键原样带回，避免用户改个上限就把 `coalesce_ms` 抹掉。
 */
import { useEffect, useMemo, useState } from "react";
import { BellRing, Check, Plus, TriangleAlert, X } from "lucide-react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/utils";
import {
  useAgentSubscription,
  useUpdateAgentSubscription,
  type AgentSubscription,
  type SubscriptionBudget,
  type SubscriptionEventType,
} from "@/lib/user-queries";

type SourceKey = "role" | "playbook" | "manual";

/** 来源只标三个词，读一眼就知道这条是自己加的还是角色带来的。 */
const SOURCE_LABEL: Record<SourceKey, string> = {
  role: "角色",
  playbook: "打法",
  manual: "手动",
};

/** 草稿：数字字段用 string，空串表示「不设」（后端允许缺键）。 */
interface Draft {
  on: string[];
  priority: number;
  where: Record<string, unknown>;
  maxWakes: string;
  maxTokens: string;
  quietStart: string;
  quietEnd: string;
  /** budget 里本页不编辑的键（如 coalesce_ms），保存时原样带回。 */
  extraBudget: Record<string, unknown>;
}

function toDraft(data: AgentSubscription): Draft {
  const budget: SubscriptionBudget = data.budget ?? {};
  const extra = { ...budget };
  delete extra.max_wakes_per_day;
  delete extra.max_tokens_per_day;
  delete extra.quiet_hours;
  const quiet = budget.quiet_hours;
  return {
    on: data.on,
    priority: data.priority,
    where: data.where,
    maxWakes: budget.max_wakes_per_day?.toString() ?? "",
    maxTokens: budget.max_tokens_per_day?.toString() ?? "",
    quietStart: Array.isArray(quiet) ? String(quiet[0]) : "",
    quietEnd: Array.isArray(quiet) ? String(quiet[1]) : "",
    extraBudget: extra,
  };
}

const INT_RE = /^\d+$/;

/** 空串 = 不设；非整数或越界给一句话，别静默改用户的数。 */
function parseBudget(draft: Draft): { budget: Record<string, unknown> } | { error: string } {
  const budget: Record<string, unknown> = { ...draft.extraBudget };

  for (const [key, raw, label] of [
    ["max_wakes_per_day", draft.maxWakes.trim(), "每日唤醒上限"],
    ["max_tokens_per_day", draft.maxTokens.trim(), "每日 token 上限"],
  ] as const) {
    if (!raw) continue;
    const value = Number(raw);
    if (!INT_RE.test(raw) || value <= 0) {
      return { error: `${label}要填正整数` };
    }
    budget[key] = value;
  }

  const start = draft.quietStart.trim();
  const end = draft.quietEnd.trim();
  if (!start && !end) {
    delete budget.quiet_hours;
    return { budget };
  }
  if (!start || !end) return { error: "静默时段要填开始和结束两个整点" };
  const from = Number(start);
  const to = Number(end);
  if (!INT_RE.test(start) || !INT_RE.test(end) || from > 23 || to > 23) {
    return { error: "静默时段是 0–23 的整点" };
  }
  budget.quiet_hours = [from, to];
  return { budget };
}

function EventChip({
  item,
  active,
  source,
  onToggle,
}: {
  item: SubscriptionEventType;
  active: boolean;
  /** 只在已订阅时给：这条是角色预设、打法预设还是手动加的。 */
  source?: SourceKey | null;
  onToggle: () => void;
}) {
  return (
    <Button
      type="button"
      size="sm"
      variant={active ? "default" : "outline"}
      className="h-8 gap-1.5"
      title={item.description}
      aria-pressed={active}
      onClick={onToggle}
    >
      {active ? <Check className="size-3.5 shrink-0" /> : null}
      <span>{item.label}</span>
      <span
        className={cn(
          "font-mono text-[10px]",
          active ? "opacity-70" : "text-muted-foreground",
        )}
      >
        {item.type}
      </span>
      {active && source ? (
        <span
          className={cn(
            "rounded-sm bg-background/20 px-1 text-[10px] leading-4",
            source === "manual" ? "opacity-60" : "opacity-90",
          )}
        >
          {SOURCE_LABEL[source]}
        </span>
      ) : null}
    </Button>
  );
}

function BudgetInput({
  id,
  label,
  value,
  onChange,
  placeholder,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
}) {
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type="number"
        min={0}
        inputMode="numeric"
        value={value}
        placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)}
      />
    </div>
  );
}

export function AgentSubscriptionPanel({ agentId }: { agentId: number }) {
  const subscription = useAgentSubscription(agentId);
  const update = useUpdateAgentSubscription(agentId);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState<string | null>(null);

  // 只在首次加载 / 切 agent 时铺草稿：保存后 setQueryData 会换掉 data 引用，
  // 若每次 data 变都重铺，用户正在改的内容会被后台刷新盖掉。
  useEffect(() => {
    setDraft(subscription.data ? toDraft(subscription.data) : null);
  }, [agentId, subscription.data?.has_policy]);

  const groups = useMemo(() => {
    const map = new Map<string, SubscriptionEventType[]>();
    for (const item of subscription.data?.available_types ?? []) {
      const list = map.get(item.group) ?? [];
      list.push(item);
      map.set(item.group, list);
    }
    return [...map.entries()];
  }, [subscription.data]);

  if (subscription.isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-9 w-56" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (!draft) {
    return (
      <Alert variant="destructive">
        <AlertTitle>订阅读取失败</AlertTitle>
        <AlertDescription>
          {(subscription.error as Error | null)?.message ?? "稍后重试"}
        </AlertDescription>
      </Alert>
    );
  }

  const wildcards = draft.on.filter((pattern) => pattern.endsWith(".*"));
  const activeSet = new Set(draft.on);
  const sources = subscription.data?.sources;
  const sourceOf = (type: string): SourceKey => {
    if (sources?.role?.includes(type)) return "role";
    if (sources?.playbook?.includes(type)) return "playbook";
    return "manual";
  };
  // 角色/打法建议、当前还没订的那些（草稿里已加的不再提示）。
  const suggested = (subscription.data?.suggested_subscriptions ?? []).filter(
    (pattern) => !activeSet.has(pattern),
  );
  const typeByPattern = new Map(
    (subscription.data?.available_types ?? []).map((item) => [item.type, item]),
  );
  const errorMessage =
    error ?? (update.error instanceof Error ? update.error.message : null);

  const toggleType = (type: string) => {
    setError(null);
    setDraft((current) => {
      if (!current) return current;
      const on = current.on.includes(type)
        ? current.on.filter((item) => item !== type)
        : [...current.on, type];
      return { ...current, on };
    });
  };

  const removePattern = (pattern: string) => {
    setError(null);
    setDraft((current) =>
      current
        ? { ...current, on: current.on.filter((item) => item !== pattern) }
        : current,
    );
  };

  const save = (on: string[] = draft.on) => {
    if (!draft) return;
    if (!on.length) {
      setError("至少订阅一个事件；不想被唤醒请停用 agent");
      return;
    }
    const parsed = parseBudget(draft);
    if ("error" in parsed) {
      setError(parsed.error);
      return;
    }
    setError(null);
    update.mutate({
      on,
      where: draft.where,
      priority: draft.priority,
      budget: parsed.budget,
    });
  };

  /** 一键采用角色/打法建议：合并进当前订阅后立刻保存（不用再点保存）。 */
  const adopt = (patterns: string[]) => {
    if (!draft) return;
    const merged = [...draft.on];
    for (const pattern of patterns) {
      if (!merged.includes(pattern)) merged.push(pattern);
    }
    setDraft((current) => (current ? { ...current, on: merged } : current));
    save(merged);
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2 text-sm font-medium">
          <BellRing className="size-4 text-muted-foreground" />
          事件唤醒
        </div>
        <div className="flex items-center gap-2">
          {update.isSuccess && !update.isPending ? (
            <span className="flex items-center gap-1 text-xs text-muted-foreground">
              <Check className="size-3.5" />
              已保存
            </span>
          ) : null}
          <Button size="sm" disabled={update.isPending} onClick={() => save()}>
            {update.isPending ? "保存中…" : "保存"}
          </Button>
        </div>
      </div>

      {errorMessage ? (
        <Alert variant="destructive">
          <AlertTitle>没有保存</AlertTitle>
          <AlertDescription>{errorMessage}</AlertDescription>
        </Alert>
      ) : null}

      {!subscription.data?.has_policy ? (
        <Alert>
          <AlertTitle>还没有订阅</AlertTitle>
          <AlertDescription>
            勾选至少一个事件再保存，否则这个 agent 不会被任何事件唤醒。
          </AlertDescription>
        </Alert>
      ) : null}

      {wildcards.length > 0 ? (
        <Alert variant="destructive">
          <TriangleAlert className="size-4" />
          <AlertTitle>有 {wildcards.length} 个通配订阅</AlertTitle>
          <AlertDescription className="space-y-2">
            <p>
              {wildcards.join("、")} 会订阅该域全部事件——这是唤醒过多的常见原因。
            </p>
            <div className="flex flex-wrap gap-1.5">
              {wildcards.map((pattern) => (
                <Button
                  key={pattern}
                  type="button"
                  size="sm"
                  variant="outline"
                  className="h-7 gap-1 font-mono text-[11px]"
                  onClick={() => removePattern(pattern)}
                >
                  {pattern}
                  <X className="size-3" />
                </Button>
              ))}
            </div>
          </AlertDescription>
        </Alert>
      ) : null}

      {suggested.length > 0 ? (
        <Card>
          <CardHeader className="flex-row items-center justify-between gap-2 pb-3">
            <CardTitle className="text-base">
              {subscription.data?.role ?? "角色"} 建议再订阅 {suggested.length} 条
            </CardTitle>
            <Button size="sm" variant="outline" onClick={() => adopt(suggested)}>
              一键采用
            </Button>
          </CardHeader>
          <CardContent className="flex flex-wrap gap-1.5">
            {suggested.map((pattern) => {
              const item = typeByPattern.get(pattern);
              return (
                <Button
                  key={pattern}
                  type="button"
                  size="sm"
                  variant="outline"
                  className="h-7 gap-1 text-xs"
                  title={item?.description}
                  onClick={() => adopt([pattern])}
                >
                  <Plus className="size-3" />
                  {item?.label ?? pattern}
                  <span className="font-mono text-[10px] text-muted-foreground">
                    {pattern}
                  </span>
                </Button>
              );
            })}
          </CardContent>
        </Card>
      ) : null}

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">事件类型</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          {groups.map(([group, items]) => (
            <section key={group} className="space-y-2">
              <div className="text-xs font-medium text-muted-foreground">
                {group}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {items.map((item) => (
                  <EventChip
                    key={item.type}
                    item={item}
                    active={activeSet.has(item.type)}
                    source={sourceOf(item.type)}
                    onToggle={() => toggleType(item.type)}
                  />
                ))}
              </div>
            </section>
          ))}
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">唤醒预算</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-3">
          <BudgetInput
            id={`max-wakes-${agentId}`}
            label="每日唤醒上限"
            value={draft.maxWakes}
            placeholder="不限"
            onChange={(value) =>
              setDraft((current) =>
                current ? { ...current, maxWakes: value } : current,
              )
            }
          />
          <BudgetInput
            id={`max-tokens-${agentId}`}
            label="每日 token 上限"
            value={draft.maxTokens}
            placeholder="不限"
            onChange={(value) =>
              setDraft((current) =>
                current ? { ...current, maxTokens: value } : current,
              )
            }
          />
          <div className="space-y-1.5">
            <Label>静默时段</Label>
            <div className="flex items-center gap-2">
              <Input
                aria-label="静默开始"
                type="number"
                min={0}
                max={23}
                inputMode="numeric"
                value={draft.quietStart}
                onChange={(event) =>
                  setDraft((current) =>
                    current
                      ? { ...current, quietStart: event.target.value }
                      : current,
                  )
                }
              />
              <span className="text-muted-foreground">–</span>
              <Input
                aria-label="静默结束"
                type="number"
                min={0}
                max={23}
                inputMode="numeric"
                value={draft.quietEnd}
                onChange={(event) =>
                  setDraft((current) =>
                    current
                      ? { ...current, quietEnd: event.target.value }
                      : current,
                  )
                }
              />
            </div>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
