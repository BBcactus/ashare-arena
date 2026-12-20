import { StockSearchInput } from "@/components/market/stock-search-input";
import { useAddPersonalWatch } from "@/lib/agent-queries";
import { useState } from "react";
import { Loader2, Plus, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import type {
  WatchConditionMetric,
  WatchConditionOp,
  WatchThresholdCondition,
} from "@/lib/agent-types";
import { beijingToday } from "@/lib/time";
import { WATCH_METRIC_LABELS, WATCH_OP_LABELS } from "@/lib/watch-conditions";

export interface AddWatchFormProps {
  disabled?: boolean;
}

/** 表单里编辑中的阈值：涨跌幅按「%」录入，提交时才换算成后端要的比例。 */
interface ConditionDraft {
  metric: WatchConditionMetric;
  op: WatchConditionOp;
  value: string;
}

const CONDITION_METRICS: WatchConditionMetric[] = [
  "change_pct",
  "price",
  "volume_ratio",
];
const CONDITION_OPS: WatchConditionOp[] = [">=", "<=", ">", "<"];
const DEFAULT_EXPIRY_DAYS = 30;

function defaultExpiry(): string {
  return beijingToday(
    new Date(Date.now() + DEFAULT_EXPIRY_DAYS * 24 * 60 * 60 * 1000),
  );
}

function draftToCondition(draft: ConditionDraft): WatchThresholdCondition | null {
  const raw = Number(draft.value);
  if (!Number.isFinite(raw) || raw <= 0) return null;
  return {
    metric: draft.metric,
    op: draft.op,
    // 涨跌幅录的是百分数（5 → 5%），后端存比例（0.05）；量比录的就是倍数
    value: String(draft.metric === "change_pct" ? raw / 100 : raw),
  };
}

/** 加自选：代码 + 到期日必填，条件可选（不填 = 涨跌停提醒）。 */
export function AddWatchForm({ disabled = false }: AddWatchFormProps) {
  const [code, setCode] = useState("");
  const [expiry, setExpiry] = useState(defaultExpiry);
  const [once, setOnce] = useState(false);
  const [drafts, setDrafts] = useState<ConditionDraft[]>([]);
  const add = useAddPersonalWatch();
  // 填了一半的条件不算数也不默默丢掉：阈值不合法就不让提交
  const parsed = drafts.map(draftToCondition);
  const ready =
    code.trim() !== "" &&
    expiry !== "" &&
    parsed.every((condition) => condition !== null) &&
    !disabled;

  const patchDraft = (index: number, patch: Partial<ConditionDraft>) => {
    setDrafts((prev) =>
      prev.map((draft, i) => (i === index ? { ...draft, ...patch } : draft)),
    );
  };

  const submit = () => {
    const value = code.trim();
    if (!ready) return;
    const conditions = parsed.filter(
      (condition): condition is WatchThresholdCondition => condition !== null,
    );
    add.mutate(
      {
        code: value,
        source: "user",
        conditions,
        on_trigger: once ? "once" : "every",
        // 到期日当天收盘后失效：日期只到天，补北京时间日终
        expires_at: `${expiry}T23:59:59+08:00`,
      },
      {
        onSuccess: () => {
          setCode("");
          setDrafts([]);
          setOnce(false);
          setExpiry(defaultExpiry());
        },
      },
    );
  };

  return (
    <div className="space-y-2">
      <div className="flex flex-col gap-2 sm:flex-row">
        <StockSearchInput
          value={code}
          onChange={setCode}
          disabled={disabled}
          className="flex-1"
        />
        <Input
          type="date"
          value={expiry}
          min={beijingToday()}
          aria-label="到期日"
          className="sm:max-w-[150px]"
          disabled={disabled}
          onChange={(event) => setExpiry(event.target.value)}
        />
        <Button
          type="button"
          disabled={!ready || add.isPending}
          onClick={submit}
        >
          {add.isPending ? (
            <Loader2 className="size-4 animate-spin" />
          ) : (
            <Plus />
          )}
          加自选
        </Button>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {drafts.map((draft, index) => (
          <div
            key={index}
            className="flex items-center gap-1 rounded-md border border-border/60 px-1 py-0.5"
          >
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={disabled}
                >
                  {WATCH_METRIC_LABELS[draft.metric]}
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start">
                <DropdownMenuRadioGroup
                  value={draft.metric}
                  onValueChange={(value) =>
                    patchDraft(index, { metric: value as WatchConditionMetric })
                  }
                >
                  {CONDITION_METRICS.map((metric) => (
                    <DropdownMenuRadioItem key={metric} value={metric}>
                      {WATCH_METRIC_LABELS[metric]}
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuContent>
            </DropdownMenu>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={disabled}
                >
                  {WATCH_OP_LABELS[draft.op]}
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start">
                <DropdownMenuRadioGroup
                  value={draft.op}
                  onValueChange={(value) =>
                    patchDraft(index, { op: value as WatchConditionOp })
                  }
                >
                  {CONDITION_OPS.map((op) => (
                    <DropdownMenuRadioItem key={op} value={op}>
                      {WATCH_OP_LABELS[op]}
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuContent>
            </DropdownMenu>
            <Input
              value={draft.value}
              inputMode="decimal"
              placeholder={
                draft.metric === "change_pct"
                  ? "%"
                  : draft.metric === "volume_ratio"
                    ? "倍"
                    : "元"
              }
              aria-label="阈值"
              className="h-8 w-16 border-0 px-1 text-right tabular-nums shadow-none"
              disabled={disabled}
              onChange={(event) =>
                patchDraft(index, { value: event.target.value.trim() })
              }
            />
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="删除条件"
              disabled={disabled}
              onClick={() =>
                setDrafts((prev) => prev.filter((_, i) => i !== index))
              }
            >
              <X className="size-3.5" />
            </Button>
          </div>
        ))}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={disabled}
          onClick={() =>
            setDrafts((prev) => [
              ...prev,
              { metric: "change_pct", op: ">=", value: "" },
            ])
          }
        >
          <Plus />
          条件
        </Button>
        <div className="flex items-center gap-1.5">
          <Switch
            id="watch-once"
            checked={once}
            disabled={disabled}
            onCheckedChange={setOnce}
          />
          <Label htmlFor="watch-once" className="text-xs text-muted-foreground">
            只提醒一次
          </Label>
        </div>
      </div>
      {add.isError ? (
        <p className="text-xs text-destructive">
          {(add.error as Error).message}
        </p>
      ) : null}
    </div>
  );
}
