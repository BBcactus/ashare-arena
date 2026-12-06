import { useEffect, useState } from "react";
import { Check } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  updateAdminAccountRules,
  type AdminAccount,
  type AdminAccountRulesInput,
} from "@/lib/admin-api";
import { BOARD_LABEL } from "@/lib/trade-rule-format";

const BUY_BOARDS = Object.entries(BOARD_LABEL);

function pctText(ratio: number) {
  return String(Number((ratio * 100).toFixed(2)));
}

/**
 * 账户硬约束（后台）：板块 / 仓位 / 日亏 / 笔数 / 打法白名单 / 禁买。
 *
 * 板块回填事故（迁移把存量账户收成 `{main}`）留下的唯一口子就是这里——批量放开板块
 * 不该靠改库。四个百分比在库里是 ratio，输入框按百分数收，提交时再除以 100。
 */
export function AdminAccountRulesDialog({
  account,
  onClose,
  onSaved,
}: {
  account: AdminAccount | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [position, setPosition] = useState("");
  const [gross, setGross] = useState("");
  const [loss, setLoss] = useState("");
  const [trades, setTrades] = useState("");
  const [boards, setBoards] = useState<string[]>([]);
  const [playbooks, setPlaybooks] = useState("");
  const [forbidden, setForbidden] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (account === null) return;
    const rules = account.rules;
    setPosition(pctText(rules.mandate.max_position_pct));
    setGross(pctText(rules.mandate.max_gross_pct));
    setLoss(pctText(rules.mandate.max_daily_loss_pct));
    setTrades(String(rules.mandate.max_trades_per_day));
    setBoards(rules.allowed_boards);
    setPlaybooks(rules.allowed_playbooks.join(", "));
    setForbidden(rules.forbidden.join(", "));
    setError(null);
  }, [account]);

  const splitKeys = (text: string) =>
    text
      .split(/[,，\s]+/)
      .map((item) => item.trim())
      .filter(Boolean);

  const save = async () => {
    if (account === null) return;
    const body: AdminAccountRulesInput = {
      allowed_boards: boards,
      allowed_playbooks: splitKeys(playbooks),
      forbidden: splitKeys(forbidden),
    };
    for (const [key, raw] of [
      ["max_position_pct", position],
      ["max_gross_pct", gross],
      ["max_daily_loss_pct", loss],
    ] as const) {
      const value = Number(raw);
      if (!Number.isFinite(value) || value <= 0 || value > 100) {
        setError("百分比要在 0 到 100 之间");
        return;
      }
      body[key] = value / 100;
    }
    const count = Number(trades);
    if (!Number.isInteger(count) || count < 0 || count > 1000) {
      setError("每日笔数要在 0 到 1000 之间");
      return;
    }
    body.max_trades_per_day = count;
    setPending(true);
    setError(null);
    try {
      await updateAdminAccountRules(account.account_id, body);
      onSaved();
      onClose();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  return (
    <Dialog open={account !== null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>执行边界 · {account?.name}</DialogTitle>
        </DialogHeader>
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-3">
            {(
              [
                ["单票上限", position, setPosition],
                ["总仓上限", gross, setGross],
                ["日亏熔断", loss, setLoss],
              ] as const
            ).map(([key, value, setter]) => (
              <div key={key} className="space-y-1.5">
                <Label>{key}</Label>
                <div className="relative">
                  <Input
                    type="number"
                    min={0.01}
                    max={100}
                    step="0.01"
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
              <Label>每日最多笔数</Label>
              <Input
                type="number"
                min={0}
                max={1000}
                step="1"
                className="tabular-nums"
                value={trades}
                onChange={(event) => setTrades(event.target.value)}
              />
            </div>
          </div>

          <div className="space-y-2">
            <Label>允许买入的板块</Label>
            <div className="flex flex-wrap gap-1.5">
              {BUY_BOARDS.map(([key, label]) => {
                const active = boards.includes(key);
                return (
                  <Button
                    key={key}
                    type="button"
                    size="sm"
                    variant={active ? "default" : "outline"}
                    aria-pressed={active}
                    onClick={() =>
                      setBoards((current) =>
                        current.includes(key)
                          ? current.filter((entry) => entry !== key)
                          : [...current, key]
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
                ? "只允许买入选中板块，卖出不受限。"
                : "未选任何板块：禁止全部板块买入。"}
            </p>
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label>允许打法</Label>
              <Input
                value={playbooks}
                placeholder="打法 key，逗号分隔；留空不限"
                onChange={(event) => setPlaybooks(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label>禁买打法</Label>
              <Input
                value={forbidden}
                placeholder="打法 key，逗号分隔"
                onChange={(event) => setForbidden(event.target.value)}
              />
            </div>
          </div>

          {account?.archived ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              已归档账户的规则不参与下单
            </Badge>
          ) : null}
          {error ? <p className="text-xs text-destructive">{error}</p> : null}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={pending}>
            取消
          </Button>
          <Button onClick={() => void save()} disabled={pending}>
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
