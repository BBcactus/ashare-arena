import * as React from "react";
import { useSearchParams } from "react-router";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/lib/utils";

/**
 * URL 驱动的页面级 Tabs（设计文档 §4.2）：选中态写 `?tab=<value>`，刷新/分享可复现。
 * 切 tab 时删掉 `page`，避免从第 3 页切过去停在不存在的页码。
 * 非法/未知的 `?tab=` 回落 default 或首个可用 tab；禁用项不可切换。
 */

export const PAGE_TABS_DEFAULT_PARAM = "tab";

export interface PageTabItem {
  readonly value: string;
  readonly label: React.ReactNode;
  readonly disabled?: boolean;
}

export interface PageTabsProps {
  readonly tabs: readonly PageTabItem[];
  readonly defaultValue?: string;
  /** 查询参数名，默认 `tab`。 */
  readonly param?: string;
  readonly onChange?: (value: string) => void;
  readonly className?: string;
}

/** 从 query string 或 URLSearchParams 读 tab 值；空串视为未指定。 */
export function tabFromSearch(
  search: URLSearchParams | string,
  param: string = PAGE_TABS_DEFAULT_PARAM,
): string | undefined {
  const params = typeof search === "string" ? new URLSearchParams(search) : search;
  const value = params.get(param);
  const trimmed = value?.trim();
  return trimmed ? trimmed : undefined;
}

/** 生成切换 tab 后的搜索参数（保留其它查询参数，清掉 page）。纯函数便于单测。 */
export function pageTabSearch(
  search: URLSearchParams | string,
  value: string,
  param: string = PAGE_TABS_DEFAULT_PARAM,
): URLSearchParams {
  const params = new URLSearchParams(typeof search === "string" ? search : search.toString());
  params.set(param, value);
  params.delete("page");
  return params;
}

function resolveActiveTab(
  tabs: readonly PageTabItem[],
  requested: string | undefined,
): string {
  const isUsable = (value: string | undefined): value is string =>
    value !== undefined && tabs.some((tab) => tab.value === value && !tab.disabled);
  if (isUsable(requested)) return requested;
  const firstEnabled = tabs.find((tab) => !tab.disabled);
  return firstEnabled?.value ?? tabs[0]?.value ?? "";
}

export function PageTabs({
  tabs,
  defaultValue,
  param = PAGE_TABS_DEFAULT_PARAM,
  onChange,
  className,
}: PageTabsProps) {
  const [searchParams, setSearchParams] = useSearchParams();

  if (tabs.length === 0) return null;

  const requested = tabFromSearch(searchParams, param) ?? defaultValue;
  const active = resolveActiveTab(tabs, requested);

  const handleValueChange = (next: string) => {
    if (next === active) return;
    setSearchParams(pageTabSearch(searchParams, next, param));
    onChange?.(next);
  };

  return (
    <Tabs
      data-slot="page-tabs"
      value={active}
      onValueChange={handleValueChange}
      className={cn("min-w-0", className)}
    >
      <TabsList>
        {tabs.map((tab) => (
          <TabsTrigger key={tab.value} value={tab.value} disabled={tab.disabled}>
            {tab.label}
          </TabsTrigger>
        ))}
      </TabsList>
    </Tabs>
  );
}
