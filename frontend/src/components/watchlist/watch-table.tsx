import { useEffect, useState } from "react";
import { Input } from "@/components/ui/input";
import { useUpdateOwnerWatch, useDeleteOwnerWatch } from "@/lib/agent-queries";
import type { MyAgent } from "@/lib/user-auth";
import { watchExpired } from "@/lib/watchlist-expiry";
import { useNavigate } from "react-router-dom";
import { Trash2 } from "lucide-react";
import { DataTable } from "@/components/ui/data-table";
import { TableCell } from "@/components/ui/table";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/market/data-state";
import type { MyWatchItem } from "@/lib/agent-types";
import type { Quote } from "@/lib/types";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";
import { conditionsText } from "@/lib/watch-conditions";
import { cn } from "@/lib/utils";
const SOURCE_LABEL: Record<MyWatchItem["source"], string> = {
  user: "我的",
  agent: "agent",
};

const WATCH_COLUMNS = [
  { key: "code", label: "代码", width: 105 },
  { key: "name", label: "名称", width: 140 },
  { key: "price", label: "现价", width: 100, align: "right" },
  { key: "change", label: "涨跌幅", width: 105, align: "right" },
  { key: "addPrice", label: "加入价", width: 105, align: "right" },
  { key: "sinceAdd", label: "加入后涨跌幅", width: 120, align: "right" },
  { key: "time", label: "行情时间", width: 155 },
  { key: "conditions", label: "条件", width: 220 },
  { key: "agent", label: "所属 agent", width: 135 },
  { key: "source", label: "来源", width: 85 },
  { key: "expiry", label: "到期", width: 110 },
  { key: "created", label: "加入时间", width: 160 },
  { key: "note", label: "备注", width: 240 },
  { key: "actions", label: "操作", width: 75, align: "right" },
] as const;
type WatchColumn = (typeof WATCH_COLUMNS)[number]["key"];
type SortColumn = Exclude<WatchColumn, "actions">;
function numberValue(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 加入后涨跌幅 = (现价 − 加入价) / 加入价；缺快照或缺行情时返回 null（显示「—」）。 */
function sinceAddValue(
  item: MyWatchItem,
  quote: Quote | undefined,
): number | null {
  const addPrice = numberValue(item.add_price);
  const currentPrice = numberValue(quote?.price);
  if (addPrice === null || addPrice === 0 || currentPrice === null) return null;
  return (currentPrice - addPrice) / addPrice;
}

function columnValue(
  column: SortColumn,
  item: MyWatchItem,
  quote: Quote | undefined,
): string | number | null {
  switch (column) {
    case "code":
      return item.code;
    case "name":
      return quote?.name || item.name;
    case "price":
      return numberValue(quote?.price);
    case "change":
      return numberValue(quote?.change_pct);
    case "addPrice":
      return numberValue(item.add_price);
    case "sinceAdd":
      return sinceAddValue(item, quote);
    case "time":
      return quote?.as_of ?? null;
    case "conditions":
      return conditionsText(item.conditions);
    case "agent":
      return item.agent_name ?? "我的";
    case "source":
      return SOURCE_LABEL[item.source];
    case "expiry":
      return item.expires_at;
    case "created":
      return item.created_at;
    case "note":
      return item.note;
  }
}

export function WatchTable({
  items,
  quotes,
  missing,
  loading = false,
  agents = [],
}: {
  items: MyWatchItem[];
  quotes: Map<string, Quote>;
  missing: string[];
  loading?: boolean;
  agents?: MyAgent[];
}) {
  const navigate = useNavigate();
  const remove = useDeleteOwnerWatch();
  const update = useUpdateOwnerWatch();
  const renderCell = (
    column: WatchColumn,
    item: MyWatchItem,
    quote: Quote | undefined,
    isMissing: boolean,
  ) => {
    switch (column) {
      case "code":
        return (
          <TableCell className="whitespace-nowrap font-mono text-xs">
            {item.code}
          </TableCell>
        );
      case "name":
        return (
          <TableCell className="whitespace-nowrap font-medium">
            {quote?.name || item.name || "—"}
          </TableCell>
        );
      case "price":
        return (
          <TableCell className="whitespace-nowrap text-right tabular-nums">
            {isMissing ? (
              <span className="text-xs text-muted-foreground">缺</span>
            ) : (
              formatPrice(quote?.price)
            )}
          </TableCell>
        );
      case "change":
        return (
          <TableCell
            className={cn(
              "whitespace-nowrap text-right tabular-nums",
              changeClass(quote?.change_pct),
            )}
          >
            {isMissing ? "—" : formatRatioPct(quote?.change_pct)}
          </TableCell>
        );
      case "addPrice":
        return (
          <TableCell className="whitespace-nowrap text-right tabular-nums">
            {item.add_price ? formatPrice(item.add_price) : "—"}
          </TableCell>
        );
      case "sinceAdd": {
        const value = sinceAddValue(item, quote);
        return (
          <TableCell
            className={cn(
              "whitespace-nowrap text-right tabular-nums",
              changeClass(value),
            )}
          >
            {value === null ? "—" : formatRatioPct(value)}
          </TableCell>
        );
      }
      case "time":
        return (
          <TableCell className="whitespace-nowrap text-right text-xs tabular-nums text-muted-foreground">
            {isMissing || !quote?.as_of ? "—" : formatBeijingTime(quote.as_of)}
          </TableCell>
        );
      case "conditions": {
        const text = `${conditionsText(item.conditions)}${item.on_trigger === "once" ? " · 只提醒一次" : ""}`;
        return (
          <TableCell
            className="max-w-[220px] truncate whitespace-nowrap text-xs text-muted-foreground"
            title={text}
          >
            {text}
          </TableCell>
        );
      }
      case "agent":
        if (item.source === "agent") return <TableCell>{item.agent_name ?? "—"}</TableCell>;
        return (
          <TableCell onClick={(event) => event.stopPropagation()}>
            <Select
              aria-label={`修改 ${item.code} 所属agent`}
              className="h-7 rounded px-1 text-xs"
              disabled={update.isPending}
              value={item.agent_id ?? "user"}
              onChange={(event) =>
                update.mutate({
                  id: item.id,
                  agent_id:
                    event.target.value === "user" ? null : event.target.value,
                })
              }
            >
              <option value="user">我的</option>
              {agents.map((agent) => (
                <option key={agent.agent_id} value={agent.agent_id}>
                  {agent.name}
                </option>
              ))}
            </Select>
          </TableCell>
        );
      case "source":
        return (
          <TableCell className="whitespace-nowrap">
            <Badge
              variant={item.source === "agent" ? "secondary" : "outline"}
              className="text-[10px]"
            >
              {SOURCE_LABEL[item.source]}
            </Badge>
          </TableCell>
        );
      case "expiry": {
        const expired = watchExpired(item.expires_at);
        return (
          <TableCell
            className={cn(
              "whitespace-nowrap text-xs tabular-nums",
              expired ? "text-destructive" : "text-muted-foreground",
            )}
          >
            {item.expires_at ? formatBeijingDate(item.expires_at) : "不过期"}
          </TableCell>
        );
      }
      case "created":
        return (
          <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
            {item.created_at
              ? formatBeijingTime(item.created_at, { date: true })
              : "—"}
          </TableCell>
        );
      case "note":
        if (item.source === "agent") return <TableCell className="truncate text-xs text-muted-foreground" title={item.note}>{item.note || "—"}</TableCell>;
        return (
          <TableCell onClick={(event) => event.stopPropagation()}>
            <NoteEditor
              item={item}
              onSave={(note) => update.mutate({ id: item.id, note })}
              busy={update.isPending}
            />
          </TableCell>
        );
      case "actions":
        if (item.source === "agent") return <TableCell className="text-right text-xs text-muted-foreground">只读</TableCell>;
        return (
          <TableCell className="whitespace-nowrap text-right tabular-nums">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={`删除 ${item.code}`}
              disabled={remove.isPending}
              onClick={(event) => {
                event.stopPropagation();
                remove.mutate(item.id);
              }}
            >
              <Trash2 />
            </Button>
          </TableCell>
        );
    }
  };

  if (loading) return <Skeleton className="h-40 w-full" />;
  if (!items.length) return <EmptyState message="当前筛选下没有自选" />;
  return (
    <div className="space-y-2">
      {update.error || remove.error ? (
        <p role="alert" className="text-xs text-destructive">
          {(update.error ?? remove.error)?.message}
        </p>
      ) : null}
      <DataTable
        rows={items}
        storageKey="ashare.watchlist.table.v1"
        columns={WATCH_COLUMNS.map((c) => ({
          ...c,
          sortable: c.key !== "actions",
          value: (item: MyWatchItem) =>
            c.key === "actions"
              ? null
              : columnValue(c.key, item, quotes.get(item.code)),
        }))}
        rowKey={(item) => item.id}
        onRowClick={(item) => navigate(`/market/stock/${item.code}`)}
        renderCell={(column, item) =>
          renderCell(
            column.key as WatchColumn,
            item,
            quotes.get(item.code),
            !quotes.has(item.code) && missing.includes(item.code),
          )
        }
      />
    </div>
  );
}

function NoteEditor({
  item,
  onSave,
  busy,
}: {
  item: MyWatchItem;
  onSave: (note: string) => void;
  busy: boolean;
}) {
  const [value, setValue] = useState(item.note);
  useEffect(() => setValue(item.note), [item.note]);
  return (
    <Input
      aria-label={`编辑 ${item.code} 备注`}
      className="h-7 text-xs"
      maxLength={200}
      value={value}
      disabled={busy}
      placeholder="点击添加备注"
      onChange={(event) => setValue(event.target.value)}
      onBlur={() => {
        if (value !== item.note) onSave(value);
      }}
      onKeyDown={(event) => {
        if (event.key === "Enter") event.currentTarget.blur();
        if (event.key === "Escape") {
          setValue(item.note);
        }
      }}
    />
  );
}
