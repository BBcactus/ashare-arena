import { ErrorState, EmptyState, TableSkeleton } from "@/components/market/data-state";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Search } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  changeClass,
  formatPrice,
  formatRatioPct,
} from "@/lib/format";
import { useMarketSearch } from "@/lib/queries";
import { cn } from "@/lib/utils";
import type { MarketSearchSector, MarketSearchStock } from "@/lib/types";

type Hit =
  | { kind: "stock"; row: MarketSearchStock }
  | { kind: "sector"; row: MarketSearchSector };

/** 顶栏全局搜索：个股 + 板块，支持拼音首字母（yhdz → 银河电子）。 */
export function GlobalSearch({ className }: { className?: string }) {
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const [keyword, setKeyword] = useState("");
  const [open, setOpen] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [active, setActive] = useState(0);
  const boxRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (expanded) inputRef.current?.focus();
  }, [expanded]);

  useEffect(() => {
    const timer = window.setTimeout(() => setKeyword(text.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [text]);

  useEffect(() => {
    const onClick = (event: MouseEvent) => {
      if (!boxRef.current?.contains(event.target as Node)) {
        setOpen(false);
        if (!text.trim()) setExpanded(false);
      }
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, []);

  const query = useMarketSearch(keyword, 20);
  const fact = query.data?.fact;
  const stocks = (fact?.stocks ?? []).slice(0, 8);
  const sectors = (fact?.sectors ?? []).slice(0, 5);
  const hits: Hit[] = [
    ...stocks.map((row) => ({ kind: "stock", row }) as Hit),
    ...sectors.map((row) => ({ kind: "sector", row }) as Hit),
  ];

  useEffect(() => {
    setActive(0);
  }, [keyword]);

  const choose = (hit: Hit) => {
    setOpen(false);
    setText("");
    setKeyword("");
    setExpanded(false);
    if (hit.kind === "stock") {
      navigate(`/market/stock/${hit.row.code}`);
    } else {
      navigate(`/market/sectors?board=${hit.row.sector_code}`);
    }
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape") {
      setOpen(false);
      if (text) {
        setText("");
        setKeyword("");
      } else {
        setExpanded(false);
      }
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (hits.length === 0) return;
      setActive((prev) =>
        (prev + (event.key === "ArrowDown" ? 1 : -1) + hits.length) % hits.length
      );
      return;
    }
    if (event.key === "Enter" && open && hits[active]) {
      choose(hits[active]);
    }
  };

  return (
    <div ref={boxRef} className={cn("relative shrink-0 transition-[width]", expanded ? "w-[min(260px,55vw)]" : "w-9", className)}>
      {expanded ? (
        <>
          <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            ref={inputRef}
            value={text}
            onChange={(event) => {
              setText(event.target.value);
              setOpen(true);
            }}
            onFocus={() => setOpen(true)}
            onKeyDown={onKeyDown}
            placeholder="搜索代码或名称"
            className="h-8 pl-8 text-xs"
            aria-label="全局搜索"
          />
        </>
      ) : (
        <Button
          type="button"
          size="icon"
          variant="ghost"
          aria-label="打开全局搜索"
          title="搜索代码或名称"
          onClick={() => setExpanded(true)}
        >
          <Search />
        </Button>
      )}

      {open && keyword.length > 0 && (
        <div className="absolute right-0 top-full z-50 mt-2 max-h-[min(50vh,360px)] w-[340px] overflow-y-auto rounded-lg border bg-card p-1 shadow-xl max-sm:fixed max-sm:inset-x-2 max-sm:top-14 max-sm:mt-0 max-sm:w-auto">
          {query.isError ? <ErrorState message={query.error.message} onRetry={() => void query.refetch()} /> : query.isFetching ? <TableSkeleton rows={3} /> : hits.length === 0 && (
            <EmptyState message={`没有匹配「${keyword}」的结果`} action={<Button size="sm" variant="outline" onClick={() => { setText(""); setKeyword(""); inputRef.current?.focus(); }}>重新搜索</Button>} />
          )}

          {stocks.length > 0 && (
            <div className="px-2 pb-1 pt-2 text-[11px] text-muted-foreground">
              个股
            </div>
          )}
          {stocks.map((row, index) => (
            <button
              key={`stock-${row.code}`}
              type="button"
              onMouseEnter={() => setActive(index)}
              onClick={() => choose({ kind: "stock", row })}
              className={cn(
                "flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-xs",
                active === index ? "bg-muted" : "hover:bg-muted/60"
              )}
            >
              <span className="min-w-0 truncate">
                {row.name}{" "}
                <span className="tabular-nums text-muted-foreground">{row.code}</span>
              </span>
              <span className="flex shrink-0 items-baseline gap-2 tabular-nums">
                <span className="tabular-nums">{formatPrice(row.price)}</span>
                <span className={cn("tabular-nums w-14 text-right", changeClass(row.change_pct))}>
                  {formatRatioPct(row.change_pct)}
                </span>
              </span>
            </button>
          ))}

          {sectors.length > 0 && (
            <div className="px-2 pb-1 pt-2 text-[11px] text-muted-foreground">
              板块
            </div>
          )}
          {sectors.map((row, index) => {
            const hitIndex = stocks.length + index;
            return (
              <button
                key={`sector-${row.sector_code}`}
                type="button"
                onMouseEnter={() => setActive(hitIndex)}
                onClick={() => choose({ kind: "sector", row })}
                className={cn(
                  "flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-xs",
                  active === hitIndex ? "bg-muted" : "hover:bg-muted/60"
                )}
              >
                <span className="min-w-0 truncate">
                  {row.sector_name}{" "}
                  <span className="tabular-nums text-muted-foreground">{row.sector_code}</span>
                </span>
                <span className={cn("shrink-0 tabular-nums", changeClass(row.change_pct))}>
                  {formatRatioPct(row.change_pct)}
                </span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
