import type { AgentId } from "@/lib/identity-ids";
import {
  useEffect,
  useMemo,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
} from "react";

import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  diffBudget,
  QUIET_HOUR_MAX,
  QUIET_HOUR_MIN,
  toBudgetDraft,
  type BudgetDraft,
} from "@/lib/agent-budget";
import {
  useAgentSubscription,
  useUpdateSubscriptionBudget,
  type SubscriptionBudget,
} from "@/lib/user-queries";

function cardHeading() {
  return (
    <CardHeader>
      <CardTitle className="text-sm">运行预算</CardTitle>
    </CardHeader>
  );
}

/** 运行预算：`wake_policy.budget` 里可编辑的四个键（上限两个 / 静默时段 / 合并窗口）。 */
export function AgentWakeBudget({ agentId }: { agentId: AgentId }) {
  const query = useAgentSubscription(agentId);

  const heading = cardHeading();

  if (query.isLoading) {
    return (
      <Card>
        {heading}
        <CardContent className="space-y-2" aria-label="加载中">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-3/4" />
        </CardContent>
      </Card>
    );
  }
  if (query.isError) {
    return (
      <Card>
        {heading}
        <CardContent>
          <ErrorState
            inline
            message={(query.error as Error).message}
            onRetry={() => void query.refetch()}
          />
        </CardContent>
      </Card>
    );
  }
  if (!query.data) {
    return (
      <Card>
        {heading}
        <CardContent>
          <EmptyState inline message="没读到这个 agent 的运行预算" />
        </CardContent>
      </Card>
    );
  }

  return (
    <BudgetFields
      agentId={agentId}
      budget={query.data.budget}
      effectiveWakes={query.data.effective_max_wakes_per_day}
    />
  );
}

function BudgetFields({
  agentId,
  budget,
  effectiveWakes,
}: {
  agentId: AgentId;
  budget: SubscriptionBudget;
  effectiveWakes: number;
}) {
  const mutation = useUpdateSubscriptionBudget(agentId);
  const initial = useMemo(
    () => toBudgetDraft(budget, effectiveWakes),
    [budget, effectiveWakes],
  );
  const [draft, setDraft] = useState<BudgetDraft>(initial);

  // 保存成功、或订阅 tab 那边改了预算后，以服务端值为准重新回显。
  useEffect(() => setDraft(initial), [initial]);

  const { changes, errors } = diffBudget(initial, draft);
  const dirty = Object.keys(changes).length > 0 || errors.length > 0;
  const save = () => {
    if (Object.keys(changes).length > 0) mutation.mutate(changes);
  };
  const field = (key: keyof BudgetDraft) => ({
    value: draft[key],
    onChange: (event: ChangeEvent<HTMLInputElement>) =>
      setDraft((prev) => ({ ...prev, [key]: event.target.value })),
    onKeyDown: (event: KeyboardEvent<HTMLInputElement>) => {
      if (event.key === "Enter" && dirty) save();
    },
  });

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">运行预算</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-center justify-between gap-3">
          <Label htmlFor="budget-wakes" className="text-sm">
            每日唤醒上限
          </Label>
          <div className="flex items-center gap-1.5">
            <Input
              id="budget-wakes"
              type="number"
              min={0}
              inputMode="numeric"
              className="h-8 w-24 text-right tabular-nums"
              {...field("wakes")}
            />
            <span className="text-[11px] text-muted-foreground">
              次/天（0 不限制）
            </span>
          </div>
        </div>

        <div className="flex items-center justify-between gap-3">
          <Label htmlFor="budget-tokens" className="text-sm">
            每日 token 上限
          </Label>
          <div className="flex items-center gap-1.5">
            <Input
              id="budget-tokens"
              type="number"
              min={0}
              inputMode="numeric"
              placeholder="平台默认"
              className="h-8 w-24 text-right tabular-nums"
              {...field("tokens")}
            />
            <span className="text-[11px] text-muted-foreground">
              token/天（0 不限制）
            </span>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3">
          <span className="text-sm">静默时段</span>
          <div className="flex items-center gap-1.5">
            <Input
              id="budget-quiet-start"
              type="number"
              min={QUIET_HOUR_MIN}
              max={QUIET_HOUR_MAX}
              inputMode="numeric"
              aria-label="静默开始（时）"
              placeholder="不静默"
              className="h-8 w-14 text-right tabular-nums"
              {...field("quietStart")}
            />
            <span className="text-[11px] text-muted-foreground">–</span>
            <Input
              id="budget-quiet-end"
              type="number"
              min={QUIET_HOUR_MIN}
              max={QUIET_HOUR_MAX}
              inputMode="numeric"
              aria-label="静默结束（时）"
              placeholder="不静默"
              className="h-8 w-14 text-right tabular-nums"
              {...field("quietEnd")}
            />
            <span className="text-[11px] text-muted-foreground">时</span>
          </div>
        </div>

        <div className="flex items-center justify-between gap-3">
          <Label htmlFor="budget-coalesce" className="text-sm">
            合并窗口
          </Label>
          <div className="flex items-center gap-1.5">
            <Input
              id="budget-coalesce"
              type="number"
              min={0}
              inputMode="numeric"
              placeholder="0"
              className="h-8 w-24 text-right tabular-nums"
              {...field("coalesceMs")}
            />
            <span className="text-[11px] text-muted-foreground">毫秒</span>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] text-muted-foreground">
            只管平台唤醒，owner 直接指令不受限
          </span>
          <Button
            size="sm"
            disabled={!dirty || errors.length > 0 || mutation.isPending}
            onClick={save}
          >
            {mutation.isPending ? "保存中…" : "保存"}
          </Button>
        </div>
        {errors.map((message) => (
          <p key={message} className="text-[11px] text-destructive">
            {message}
          </p>
        ))}
        {mutation.error ? (
          <p className="text-[11px] text-destructive">
            {(mutation.error as Error).message}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
