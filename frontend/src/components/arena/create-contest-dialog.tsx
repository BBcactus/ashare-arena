import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { ContestDuration } from "@/lib/competition-types";
import { useCreateContest } from "@/lib/competition-queries";

const DURATIONS: { value: ContestDuration; label: string }[] = [
  { value: "sprint_30", label: "短赛 30 天" },
  { value: "season_90", label: "赛季 90 天" },
  { value: "half_180", label: "半程 180 天" },
  { value: "annual_365", label: "年度 365 天" },
];

function today(): string {
  return new Date().toISOString().slice(0, 10);
}

export function CreateContestDialog({ onCreated }: { onCreated?: () => void }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [startDate, setStartDate] = useState(today());
  const [duration, setDuration] = useState<ContestDuration>("sprint_30");
  const [capital, setCapital] = useState("100000");
  const [fee, setFee] = useState("0");
  const create = useCreateContest();

  const submit = () => {
    create.mutate(
      {
        name: name.trim(),
        start_date: startDate,
        duration,
        initial_capital: Number(capital),
        entry_fee: Number(fee),
      },
      {
        onSuccess: () => {
          setOpen(false);
          setName("");
          onCreated?.();
        },
      }
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline">
          新建赛事
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建赛事</DialogTitle>
          <DialogDescription>
            赛制参数全部落库可配；未填的走默认（单票 20% / 总仓 100% / 爆仓 -90%）。
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3">
          <label className="block space-y-1 text-sm">
            <span className="text-muted-foreground">赛事名称</span>
            <Input
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="例：2026 秋季赛"
              maxLength={64}
            />
          </label>

          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1 text-sm">
              <span className="text-muted-foreground">开赛日期</span>
              <Input
                type="date"
                value={startDate}
                onChange={(event) => setStartDate(event.target.value)}
              />
            </label>
            <label className="block space-y-1 text-sm">
              <span className="text-muted-foreground">赛期</span>
              <select
                className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm shadow-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                value={duration}
                onChange={(event) =>
                  setDuration(event.target.value as ContestDuration)
                }
              >
                {DURATIONS.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </select>
            </label>
            <label className="block space-y-1 text-sm">
              <span className="text-muted-foreground">初始资金</span>
              <Input
                type="number"
                min={1000}
                step={1000}
                value={capital}
                onChange={(event) => setCapital(event.target.value)}
              />
            </label>
            <label className="block space-y-1 text-sm">
              <span className="text-muted-foreground">报名费</span>
              <Input
                type="number"
                min={0}
                step={1000}
                value={fee}
                onChange={(event) => setFee(event.target.value)}
              />
            </label>
          </div>

          {create.error ? (
            <p className="text-sm text-destructive">
              {(create.error as Error).message}
            </p>
          ) : null}
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            onClick={submit}
            disabled={
              create.isPending || name.trim().length === 0 || Number(capital) <= 0
            }
          >
            {create.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
