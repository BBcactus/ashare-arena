import { useEffect, useId, useRef, useState } from "react";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { useMarketSearch } from "@/lib/queries";
import { cn } from "@/lib/utils";
export function StockSearchInput({
  value,
  onChange,
  onSelect,
  disabled,
  className,
  placeholder = "代码 / 名称 / 拼音",
  label = "搜索股票",
}: {
  value: string;
  onChange: (value: string) => void;
  onSelect?: (stock: { code: string; name: string }) => void;
  disabled?: boolean;
  className?: string;
  placeholder?: string;
  label?: string;
}) {
  const [query, setQuery] = useState(value);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const listId = useId();
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(value.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [value]);
  useEffect(() => {
    const close = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", close);
    return () => document.removeEventListener("pointerdown", close);
  }, []);
  const search = useMarketSearch(open ? query : "", 8);
  const rows = query === value.trim() && !search.isPlaceholderData
    ? search.data?.fact?.stocks ?? []
    : [];
  const activeIndex = Math.min(active, Math.max(0, rows.length - 1));
  const showResults = open && value.trim().length > 0;
  const pick = (stock: { code: string; name: string }) => {
    onChange(stock.code);
    onSelect?.(stock);
    setOpen(false);
  };
  return (
    <div
      ref={root}
      className={cn("relative min-w-0", className)}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false);
      }}
    >
      <Input
        value={value}
        disabled={disabled}
        aria-label={label}
        role="combobox"
        aria-autocomplete="list"
        aria-expanded={showResults}
        aria-controls={showResults ? listId : undefined}
        aria-activedescendant={open && rows.length > 0 ? `${listId}-${activeIndex}` : undefined}
        autoComplete="off"
        placeholder={placeholder}
        onFocus={() => setOpen(true)}
        onChange={(event) => {
          onChange(event.target.value);
          setActive(0);
          setOpen(true);
        }}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === "Escape") setOpen(false);
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            setOpen(true);
            if (rows.length) setActive((index) =>
              (index + (event.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length,
            );
          }
          if (
            event.key === "Enter" &&
            !event.nativeEvent.isComposing &&
            open &&
            rows.length
          ) {
            event.preventDefault();
            pick(rows[activeIndex]);
          }
        }}
      />
      {showResults ? (
        <div
          role="listbox"
          id={listId}
          aria-label="股票搜索结果"
          className="absolute left-0 top-full z-40 mt-1 max-h-64 min-w-full overflow-auto rounded-md border bg-popover p-1 shadow-md"
        >
          {rows.length === 0 ? (
            <div role="status" className="px-2 py-2 text-xs text-muted-foreground">
              {query !== value.trim() || search.isFetching
                ? "搜索中…"
                : search.isError
                  ? "搜索失败，请重新输入"
                  : "没有匹配的股票"}
            </div>
          ) : null}
          {rows.map((stock, index) => (
            <Button
              key={stock.code}
              type="button"
              role="option"
              id={`${listId}-${index}`}
              aria-selected={index === activeIndex}
              tabIndex={-1}
              variant="ghost"
              className={cn("h-8 w-full justify-between gap-3 px-2 text-xs", index === activeIndex && "bg-accent")}
              onMouseEnter={() => setActive(index)}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => pick(stock)}
            >
              <span className="truncate">{stock.name}</span>
              <span className="font-mono text-muted-foreground">
                {stock.code}
              </span>
            </Button>
          ))}
        </div>
      ) : null}
    </div>
  );
}
