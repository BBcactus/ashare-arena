import type { ReactNode } from "react";
import { MoreHorizontal } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { formatBeijingTime } from "@/lib/time";

export function TableIdentity({ name, id, subtitle }: { name: ReactNode; id: string; subtitle?: ReactNode }) {
  return <div className="min-w-0 space-y-1">
    <div className="flex min-w-0 items-center gap-1.5">
      <div className="min-w-0 truncate text-sm font-medium" title={typeof name === "string" ? name : undefined}>{name}</div>
      <Tooltip><TooltipTrigger asChild><span className="shrink-0" onClick={(event) => event.stopPropagation()}>
        <CopyButton value={id} label="复制 ID" iconOnly variant="ghost" className="h-6 w-6 p-0" />
      </span></TooltipTrigger><TooltipContent>复制 ID：{id}</TooltipContent></Tooltip>
    </div>
    {subtitle ? <div className="truncate text-xs text-muted-foreground">{subtitle}</div> : null}
  </div>;
}

export function TableTime({ value }: { value: string | null | undefined }) {
  if (!value) return <span className="text-muted-foreground">—</span>;
  const [date, time] = formatBeijingTime(value, { date: true }).split(" ");
  return <div className="whitespace-nowrap tabular-nums"><div>{date}</div><div className="text-xs text-muted-foreground">{time}</div></div>;
}

export interface RowAction { label: string; onSelect: () => void; disabled?: boolean; destructive?: boolean; title?: string }
export function RowActions({ label, actions }: { label: string; actions: RowAction[] }) {
  return <DropdownMenu><Tooltip><TooltipTrigger asChild><DropdownMenuTrigger asChild>
    <Button variant="ghost" size="icon" aria-label={`${label}的操作`} onClick={(event) => event.stopPropagation()}><MoreHorizontal /></Button>
  </DropdownMenuTrigger></TooltipTrigger><TooltipContent>更多操作</TooltipContent></Tooltip>
    <DropdownMenuContent align="end" onClick={(event) => event.stopPropagation()}>
      {actions.map((action) => <DropdownMenuItem key={action.label} disabled={action.disabled} title={action.title} className={action.destructive ? "text-destructive focus:text-destructive" : undefined} onSelect={action.onSelect}>{action.label}</DropdownMenuItem>)}
    </DropdownMenuContent>
  </DropdownMenu>;
}
