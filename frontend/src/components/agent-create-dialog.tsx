import { useMemo, useState, type ReactNode } from "react";
import { Check, ChevronsUpDown, Plus } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { useStrategyPlaybooks, useStrategyRoles } from "@/lib/strategy-queries";
import { useCreateMyAgent } from "@/lib/user-queries";
import type { MyAgent } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

interface CatalogOption {
  value: string;
  label: string;
  /** cmdk 的过滤串：名字、风格、标签都参与搜索。 */
  search: string;
  node: ReactNode;
}

function CatalogPicker({
  value,
  placeholder,
  searchPlaceholder,
  emptyText,
  options,
  disabled,
  onSelect,
}: {
  value: string;
  placeholder: string;
  searchPlaceholder: string;
  emptyText: string;
  options: CatalogOption[];
  disabled?: boolean;
  onSelect: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const selected = options.find((option) => option.value === value);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          aria-expanded={open}
          disabled={disabled}
          className="w-full justify-between font-normal"
        >
          <span className={cn("truncate", !selected && "text-muted-foreground")}>
            {selected?.label ?? placeholder}
          </span>
          <ChevronsUpDown className="ml-2 size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-[--radix-popover-trigger-width] p-0"
      >
        <Command>
          <CommandInput placeholder={searchPlaceholder} />
          <CommandList>
            <CommandEmpty>{emptyText}</CommandEmpty>
            <CommandGroup>
              {options.map((option) => (
                <CommandItem
                  key={option.value}
                  value={option.search}
                  onSelect={() => {
                    onSelect(option.value);
                    setOpen(false);
                  }}
                >
                  <Check
                    className={cn(
                      "mr-2 size-4 shrink-0",
                      option.value === value ? "opacity-100" : "opacity-0"
                    )}
                  />
                  {option.node}
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

/** 0–1 的比例换成输入框里的百分数（20 表示 20%）。 */
function percentText(value: number | null | undefined) {
  return value == null ? "" : String(+(value * 100).toFixed(2));
}

/** 百分数输入框的值换回 0–1；留空表示「用角色的 mandate」。 */
function percentValue(text: string) {
  const trimmed = text.trim();
  if (!trimmed) return undefined;
  const value = Number(trimmed);
  return Number.isFinite(value) ? value / 100 : undefined;
}

const NO_PLAYBOOK = "__none__";

/**
 * 新建 agent：先选角色（目录只读，来自 strategy 域），再选打法。
 * 角色必选——后端按角色的 mandate 兜底比例，手打一个不存在的角色会被拒。
 * `trigger` 让对话页能复用同一个弹窗做首次接入；`onCreated` 把新建结果交给调用方
 * （接入弹窗要立刻选中它并生成提示词，群管理要顺手把它拉进群）。
 */
export function CreateAgentDialog({
  trigger,
  onCreated,
}: {
  trigger?: ReactNode;
  onCreated?: (agent: MyAgent) => void;
}) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [role, setRole] = useState("");
  const [playbookId, setPlaybookId] = useState("");
  const [positionPct, setPositionPct] = useState("");
  const [grossPct, setGrossPct] = useState("");
  const [dailyLossPct, setDailyLossPct] = useState("");
  const [tradesPerDay, setTradesPerDay] = useState("");
  const mutation = useCreateMyAgent();
  const rolesQuery = useStrategyRoles(open);
  const playbooksQuery = useStrategyPlaybooks(open);

  const roles = rolesQuery.data?.fact.items ?? [];
  const playbooks = playbooksQuery.data?.fact.items ?? [];
  const selectedRole = roles.find((item) => item.name === role);

  const roleOptions = useMemo<CatalogOption[]>(
    () =>
      roles.map((item) => ({
        value: item.name,
        label: item.name,
        search: `${item.name} ${item.style ?? ""} ${item.tags.join(" ")}`,
        node: (
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <div className="min-w-0 flex-1">
              <div className="truncate">{item.name}</div>
              {item.style ? (
                <div className="truncate text-xs text-muted-foreground">
                  {item.style}
                </div>
              ) : null}
            </div>
            <div className="flex shrink-0 gap-1">
              {item.tags.slice(0, 2).map((tag) => (
                <Badge
                  key={tag}
                  variant="secondary"
                  className="px-1.5 py-0 text-[10px] font-normal"
                >
                  {tag}
                </Badge>
              ))}
            </div>
          </div>
        ),
      })),
    [roles]
  );

  const playbookOptions = useMemo<CatalogOption[]>(() => {
    if (!selectedRole) return [];
    const allowed = selectedRole.allowed_playbooks;
    // 口径见 `docs/mcp-tools.md` 与 `mcp_server.py` 的 role_create：**空数组 = 不限**。
    // 列是 NOT NULL，`null` 只会在老数据里出现，两个都当「不限」。
    const visible =
      allowed === null || allowed.length === 0
        ? playbooks
        : playbooks.filter((item) => allowed.includes(item.key));
    return [
      {
        value: NO_PLAYBOOK,
        label: "不绑定",
        search: "不绑定",
        node: <span className="text-muted-foreground">不绑定</span>,
      },
      ...visible.flatMap((item) =>
        item.id === null
          ? []
          : [
              {
                value: String(item.id),
                label: item.name,
                search: `${item.key} ${item.name}`,
                node: (
                  <div className="flex min-w-0 flex-1 items-baseline gap-2">
                    <span className="truncate">{item.name}</span>
                    <span className="shrink-0 font-mono text-xs text-muted-foreground">
                      {item.key}
                    </span>
                  </div>
                ),
              },
            ]
      ),
    ];
  }, [selectedRole, playbooks]);

  const reset = () => {
    setName("");
    setRole("");
    setPlaybookId("");
    setPositionPct("");
    setGrossPct("");
    setDailyLossPct("");
    setTradesPerDay("");
  };

  const selectRole = (next: string) => {
    setRole(next);
    setPlaybookId("");
    const mandate = roles.find((item) => item.name === next)?.mandate;
    setPositionPct(percentText(mandate?.max_position_pct));
    setGrossPct(percentText(mandate?.max_gross_pct));
    setDailyLossPct(percentText(mandate?.max_daily_loss_pct));
    setTradesPerDay(
      mandate?.max_trades_per_day == null
        ? ""
        : String(mandate.max_trades_per_day)
    );
  };

  const submit = () => {
    if (!name.trim() || !role) return;
    const trades = tradesPerDay.trim() === "" ? undefined : Number(tradesPerDay);
    mutation.mutate(
      {
        name: name.trim(),
        role,
        playbook_id: playbookId ? Number(playbookId) : null,
        max_position_pct: percentValue(positionPct),
        max_gross_pct: percentValue(grossPct),
        max_daily_loss_pct: percentValue(dailyLossPct),
        max_trades_per_day:
          trades !== undefined && Number.isFinite(trades)
            ? Math.trunc(trades)
            : undefined,
      },
      {
        onSuccess: (agent) => {
          reset();
          setOpen(false);
          onCreated?.(agent);
        },
      }
    );
  };

  const error = mutation.error ?? rolesQuery.error ?? playbooksQuery.error;

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) reset();
      }}
    >
      <DialogTrigger asChild>
        {trigger ?? (
          <Button size="sm">
            <Plus className="mr-1 size-4" />
            新建 agent
          </Button>
        )}
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建 agent</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="agent-name">名字</Label>
            <Input
              id="agent-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="比如：小打板"
            />
          </div>
          <div className="space-y-1.5">
            <Label>角色</Label>
            <CatalogPicker
              value={role}
              placeholder={rolesQuery.isPending ? "加载中…" : "选择角色"}
              searchPlaceholder="搜角色 / 风格 / 标签"
              emptyText="没有匹配的角色"
              options={roleOptions}
              disabled={rolesQuery.isPending}
              onSelect={selectRole}
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label htmlFor="agent-position">单票上限 %</Label>
              <Input
                id="agent-position"
                inputMode="decimal"
                value={positionPct}
                disabled={!selectedRole}
                onChange={(e) => setPositionPct(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="agent-gross">总仓位 %</Label>
              <Input
                id="agent-gross"
                inputMode="decimal"
                value={grossPct}
                disabled={!selectedRole}
                onChange={(e) => setGrossPct(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="agent-loss">日止损 %</Label>
              <Input
                id="agent-loss"
                inputMode="decimal"
                value={dailyLossPct}
                disabled={!selectedRole}
                onChange={(e) => setDailyLossPct(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="agent-trades">日交易次数</Label>
              <Input
                id="agent-trades"
                inputMode="numeric"
                value={tradesPerDay}
                disabled={!selectedRole}
                onChange={(e) => setTradesPerDay(e.target.value)}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label>打法</Label>
            <CatalogPicker
              value={playbookId || NO_PLAYBOOK}
              placeholder={selectedRole ? "不绑定" : "先选角色"}
              searchPlaceholder="搜打法"
              emptyText="没有匹配的打法"
              options={playbookOptions}
              disabled={!selectedRole}
              onSelect={(next) =>
                setPlaybookId(next === NO_PLAYBOOK ? "" : next)
              }
            />
          </div>
          {error ? (
            <p className="text-xs text-destructive">{(error as Error).message}</p>
          ) : null}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            onClick={submit}
            disabled={mutation.isPending || !name.trim() || !role}
          >
            {mutation.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
