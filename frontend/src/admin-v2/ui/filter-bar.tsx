/**
 * `FilterBar` + `MultiSelectFacet`：列表页筛选条（设计文档 §4.2）。
 *
 * - 左侧：搜索框 + 2–3 个可见 facet + 可选「更多筛选」Popover；
 * - 右侧：有筛选时才显示「重置」，刷新按钮始终可用（刷新中禁用并转圈）；
 * - 筛选值全部进 URL（由 `useUrlListState` 管理），变更重置 `page=1`；
 * - 不加说明性小字。
 */
import * as React from "react";
import {
  ChevronDown,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { SearchInput } from "@/components/ui/search-input";
import { cn } from "@/lib/utils";
import { EmptyState } from "./states";

export interface FacetOption {
  readonly value: string;
  readonly label: string;
}

export interface MultiSelectFacetProps {
  readonly label: string;
  readonly options: readonly FacetOption[];
  readonly selected: readonly string[];
  readonly onChange: (selected: string[]) => void;
  readonly disabled?: boolean;
  readonly className?: string;
  readonly emptyText?: string;
  readonly clearLabel?: string;
}

/** 纯函数：勾选/取消一个选项，返回新数组（保持首次出现顺序）。 */
export function toggleFacetValue(
  selected: readonly string[],
  value: string,
  checked: boolean,
): string[] {
  if (checked) {
    return selected.includes(value) ? [...selected] : [...selected, value];
  }
  return selected.filter((item) => item !== value);
}

/** 多选 facet：描边按钮触发 Popover，选项为 Checkbox 列表，按钮上显示已选数量徽标。 */
export function MultiSelectFacet({
  label,
  options,
  selected,
  onChange,
  disabled = false,
  className,
  emptyText = "暂无可选项",
  clearLabel = "清空",
}: MultiSelectFacetProps) {
  const baseId = React.useId();
  const selectedSet = new Set(selected);

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={disabled}
          className={cn("h-8 gap-1.5 px-2.5 text-xs font-normal", className)}
        >
          <span>{label}</span>
          {selected.length > 0 ? (
            <Badge
              variant="secondary"
              className="h-5 min-w-5 justify-center rounded px-1 text-xs leading-none tabular-nums"
            >
              {selected.length}
            </Badge>
          ) : null}
          <ChevronDown className="size-3.5 opacity-60" aria-hidden="true" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-60 p-1.5">
        <div role="group" aria-label={label} className="max-h-64 overflow-y-auto">
          {options.length === 0 ? (
            <EmptyState message={emptyText} inline className="px-2 py-3 text-xs" />
          ) : (
            options.map((option, index) => {
              const optionId = `${baseId}-${index}`;
              const checked = selectedSet.has(option.value);
              return (
                <Label
                  key={option.value}
                  htmlFor={optionId}
                  className="flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-sm font-normal hover:bg-muted/50"
                >
                  <Checkbox
                    id={optionId}
                    checked={checked}
                    onChange={(event) =>
                      onChange(
                        toggleFacetValue(selected, option.value, event.target.checked),
                      )
                    }
                  />
                  <span className="truncate">{option.label}</span>
                </Label>
              );
            })
          )}
        </div>
        {selected.length > 0 ? (
          <div className="mt-1 border-t pt-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 w-full justify-start px-2 text-xs text-muted-foreground"
              onClick={() => onChange([])}
            >
              {clearLabel}
            </Button>
          </div>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}

export interface FilterBarProps {
  readonly keyword?: string;
  readonly onKeywordChange?: (value: string) => void;
  readonly keywordPlaceholder?: string;
  readonly searchLabel?: string;
  /** 直接放 2–3 个可见 facet（通常是 `MultiSelectFacet`）。 */
  readonly facets?: React.ReactNode;
  /** 「更多筛选」Popover 的内容（不传则不显示触发按钮）。 */
  readonly moreFilters?: React.ReactNode;
  readonly moreFiltersLabel?: string;
  /** 是否已有筛选条件；为 true 且提供 onReset 才显示「重置」。 */
  readonly active?: boolean;
  readonly onReset?: () => void;
  readonly resetLabel?: string;
  readonly onRefresh?: () => void;
  readonly isRefreshing?: boolean;
  readonly refreshLabel?: string;
  readonly children?: React.ReactNode;
  readonly className?: string;
}

export function FilterBar({
  keyword,
  onKeywordChange,
  keywordPlaceholder = "搜索",
  searchLabel = "搜索",
  facets,
  moreFilters,
  moreFiltersLabel = "更多筛选",
  active = false,
  onReset,
  resetLabel = "重置",
  onRefresh,
  isRefreshing = false,
  refreshLabel = "刷新",
  children,
  className,
}: FilterBarProps) {
  return (
    <div
      data-slot="filter-bar"
      className={cn("flex flex-wrap items-center gap-2", className)}
    >
      {onKeywordChange ? (
        <SearchInput
          value={keyword ?? ""}
          onChange={(event) => onKeywordChange(event.target.value)}
          onClear={() => {
            if ((keyword ?? "") !== "") onKeywordChange("");
          }}
          placeholder={keywordPlaceholder}
          aria-label={searchLabel}
          className="w-full sm:w-56"
        />
      ) : null}
      {facets}
      {children}
      {moreFilters ? (
        <Popover>
          <PopoverTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 gap-1.5 px-2.5 text-xs font-normal"
            >
              <SlidersHorizontal className="size-3.5" aria-hidden="true" />
              {moreFiltersLabel}
            </Button>
          </PopoverTrigger>
          <PopoverContent align="start" className="w-72 space-y-3">
            {moreFilters}
          </PopoverContent>
        </Popover>
      ) : null}
      <div data-slot="filter-bar-actions" className="ml-auto flex items-center gap-2">
        {active && onReset ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-8 gap-1.5 px-2.5 text-xs"
            onClick={onReset}
          >
            <RotateCcw className="size-3.5" aria-hidden="true" />
            {resetLabel}
          </Button>
        ) : null}
        {onRefresh ? (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-8 gap-1.5 px-2.5 text-xs"
            disabled={isRefreshing}
            aria-busy={isRefreshing || undefined}
            onClick={onRefresh}
          >
            <RefreshCw
              className={cn("size-3.5", isRefreshing && "animate-spin")}
              aria-hidden="true"
            />
            {refreshLabel}
          </Button>
        ) : null}
      </div>
    </div>
  );
}
