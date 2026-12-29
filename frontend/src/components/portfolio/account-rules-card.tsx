import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Check, ChevronDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { useUpdateAccountRules } from "@/lib/account-queries";
import { formatRatioPct } from "@/lib/format";
import { listPlaybooks } from "@/lib/strategy-api";
import type { AccountDetail } from "@/lib/account-types";

function percentText(value: number) {
  return String(Number((value * 100).toFixed(2)));
}

const BUY_BOARDS = [
  { key: "main", label: "主板" },
  { key: "gem", label: "创业板" },
  { key: "star", label: "科创板" },
  { key: "bse", label: "北交所" },
] as const;

/** 股票账户的交易硬约束。角色只决定 agent 的决策方式，不替代账户的执行权限。 */
export function AccountRulesCard({
  account,
  collapsible = false,
}: {
  account: AccountDetail;
  collapsible?: boolean;
}) {
  const [expanded, setExpanded] = useState(!collapsible);
  const rules = account.rules;
  const readOnly = account.archived || account.source === "contest";
  const update = useUpdateAccountRules(account.account_id);
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks"],
    queryFn: () => listPlaybooks(),
    staleTime: 60_000,
  });
  const [position, setPosition] = useState(
    percentText(rules.mandate.max_position_pct),
  );
  const [gross, setGross] = useState(percentText(rules.mandate.max_gross_pct));
  const [loss, setLoss] = useState(
    percentText(rules.mandate.max_daily_loss_pct),
  );
  const [trades, setTrades] = useState(
    String(rules.mandate.max_trades_per_day),
  );
  const [allowed, setAllowed] = useState<string[]>(rules.allowed_playbooks);
  const [boards, setBoards] = useState<string[]>(rules.allowed_boards);
  const allowedKey = JSON.stringify(rules.allowed_playbooks);
  const boardsKey = JSON.stringify(rules.allowed_boards);

  useEffect(() => {
    setPosition(percentText(rules.mandate.max_position_pct));
    setGross(percentText(rules.mandate.max_gross_pct));
    setLoss(percentText(rules.mandate.max_daily_loss_pct));
    setTrades(String(rules.mandate.max_trades_per_day));
    setAllowed(rules.allowed_playbooks);
    setBoards(rules.allowed_boards);
  }, [
    account.account_id,
    rules.mandate.max_position_pct,
    rules.mandate.max_gross_pct,
    rules.mandate.max_daily_loss_pct,
    rules.mandate.max_trades_per_day,
    allowedKey,
    boardsKey,
  ]);

  const percent = (value: string) =>
    value.trim() !== "" &&
    Number.isFinite(Number(value)) &&
    Number(value) > 0 &&
    Number(value) <= 100;
  const tradesValue = Number(trades);
  const tradesValid =
    Number.isInteger(tradesValue) && tradesValue >= 0 && tradesValue <= 1000;
  const valid =
    percent(position) &&
    percent(gross) &&
    percent(loss) &&
    Number(position) <= Number(gross) &&
    tradesValid;
  const dirty =
    position !== percentText(rules.mandate.max_position_pct) ||
    gross !== percentText(rules.mandate.max_gross_pct) ||
    loss !== percentText(rules.mandate.max_daily_loss_pct) ||
    trades !== String(rules.mandate.max_trades_per_day) ||
    JSON.stringify([...boards].sort()) !==
      JSON.stringify([...rules.allowed_boards].sort()) ||
    JSON.stringify([...allowed].sort()) !==
      JSON.stringify([...rules.allowed_playbooks].sort());
  const choices = (playbooks.data?.fact?.items ?? []).filter(
    (item) => item.id !== null,
  );

  const save = () =>
    update.mutate({
      max_position_pct: Number(position) / 100,
      max_gross_pct: Number(gross) / 100,
      max_daily_loss_pct: Number(loss) / 100,
      max_trades_per_day: tradesValue,
      allowed_boards: boards,
      allowed_playbooks: allowed,
    });

  return (
    <Card>
      {collapsible ? (
        <button
          type="button"
          className="flex w-full items-center justify-between gap-3 px-4 py-4 text-left"
          aria-expanded={expanded}
          aria-controls={`account-rules-${account.account_id}`}
          onClick={() => setExpanded((value) => !value)}
        >
          <span>
            <span className="block text-sm font-semibold">账户执行边界</span>
            <span className="mt-1 block text-xs text-muted-foreground">
              账户级硬限制 · 下单时强制校验
            </span>
          </span>
          <ChevronDown
            className={`size-4 shrink-0 transition-transform ${expanded ? "rotate-180" : ""}`}
          />
        </button>
      ) : (
        <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
          <CardTitle className="text-sm">账户执行边界</CardTitle>
          <span className="text-xs text-muted-foreground">
            账户级硬限制 · 下单时强制校验
          </span>
        </CardHeader>
      )}
      <div id={`account-rules-${account.account_id}`} hidden={!expanded}>
        <CardContent className="space-y-4">
          <fieldset
            disabled={readOnly || update.isPending}
            className="min-w-0 space-y-4"
          >
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {(
                [
                  ["account-position", "单票上限", position, setPosition],
                  ["account-gross", "总仓上限", gross, setGross],
                  ["account-loss", "日亏熔断", loss, setLoss],
                ] as const
              ).map(([id, label, value, setter]) => (
                <div key={id} className="space-y-1.5">
                  <Label htmlFor={id}>{label}</Label>
                  <div className="relative">
                    <Input
                      id={id}
                      type="number"
                      min={0.01}
                      max={100}
                      step="0.01"
                      inputMode="decimal"
                      className="pr-8 tabular-nums"
                      value={value}
                      onChange={(event) => setter(event.target.value)}
                    />
                    <span className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 text-xs text-muted-foreground">
                      %
                    </span>
                  </div>
                </div>
              ))}
              <div className="space-y-1.5">
                <Label htmlFor="account-trades">每日最大笔数</Label>
                <Input
                  id="account-trades"
                  type="number"
                  min={0}
                  max={1000}
                  step="1"
                  inputMode="numeric"
                  value={trades}
                  onChange={(event) => setTrades(event.target.value)}
                />
              </div>
            </div>

            <section className="space-y-2">
              <Label>板块买入权限</Label>
              <div className="flex flex-wrap gap-1.5">
                {BUY_BOARDS.map(({ key, label }) => {
                  const active = boards.includes(key);
                  return (
                    <Button
                      key={key}
                      type="button"
                      size="sm"
                      variant={active ? "default" : "outline"}
                      aria-pressed={active}
                      disabled={account.archived || update.isPending}
                      onClick={() =>
                        setBoards((current) =>
                          current.includes(key)
                            ? current.filter((entry) => entry !== key)
                            : [...current, key],
                        )
                      }
                    >
                      {active ? <Check /> : null}
                      {label}
                    </Button>
                  );
                })}
              </div>
              <p className="text-xs text-muted-foreground">
                {boards.length
                  ? "仅允许买入选中板块；卖出不受板块权限限制。"
                  : "未选任何板块：禁止所有板块买入，仍允许卖出。"}
              </p>
            </section>

            <section className="space-y-2">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <Label>允许使用的打法</Label>
                <span className="text-xs text-muted-foreground">
                  {allowed.length
                    ? "仅允许选中打法；下单时强制校验"
                    : "未设白名单，所有打法均可用"}
                </span>
              </div>
              {playbooks.isPending ? (
                <Skeleton className="h-10 w-full" />
              ) : (
                <div className="flex flex-wrap gap-1.5">
                  {choices.map((item) => {
                    const key = item.key;
                    const active = allowed.includes(key);
                    return (
                      <Button
                        key={key}
                        type="button"
                        size="sm"
                        variant={active ? "default" : "outline"}
                        aria-pressed={active}
                        onClick={() =>
                          setAllowed((current) =>
                            active
                              ? current.filter((entry) => entry !== key)
                              : [...current, key],
                          )
                        }
                      >
                        {active ? <Check /> : null}
                        {item.name}
                        <span className="font-mono text-[10px] opacity-70">
                          {key}
                        </span>
                      </Button>
                    );
                  })}
                  {allowed.length ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      onClick={() => setAllowed([])}
                    >
                      清空白名单
                    </Button>
                  ) : null}
                </div>
              )}
              {playbooks.isError ? (
                <p className="text-xs text-destructive">
                  读取打法列表失败：{(playbooks.error as Error).message}
                </p>
              ) : null}
            </section>
          </fieldset>
          <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3">
            <span className="text-xs text-muted-foreground">
              当前硬限：单票 {formatRatioPct(rules.mandate.max_position_pct)} ·
              总仓 {formatRatioPct(rules.mandate.max_gross_pct)} · 日亏{" "}
              {formatRatioPct(rules.mandate.max_daily_loss_pct)} ·{" "}
              {rules.allowed_playbooks.length
                ? `允许 ${rules.allowed_playbooks.length} 种打法`
                : "打法不限"}
              {" · 买入板块："}
              {rules.allowed_boards.length
                ? BUY_BOARDS.filter(({ key }) =>
                    rules.allowed_boards.includes(key),
                  )
                    .map(({ label }) => label)
                    .join("、")
                : "未开通"}
            </span>
            <Button
              size="sm"
              disabled={!valid || !dirty || update.isPending || readOnly}
              onClick={save}
            >
              {update.isPending ? "保存中…" : "保存账户限制"}
            </Button>
          </div>
          {Number(position) > Number(gross) &&
          percent(position) &&
          percent(gross) ? (
            <p className="text-xs text-destructive">单票上限不能高于总仓上限</p>
          ) : null}
          {update.error ? (
            <p className="text-xs text-destructive">
              {(update.error as Error).message}
            </p>
          ) : null}
          {account.archived ? (
            <p className="text-xs text-muted-foreground">
              归档账户不可修改交易限制
            </p>
          ) : null}
          {account.source === "contest" ? (
            <p className="text-xs text-muted-foreground">
              比赛账户的交易规则由赛制指定。
            </p>
          ) : null}
        </CardContent>
      </div>
    </Card>
  );
}
