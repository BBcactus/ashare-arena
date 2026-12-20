import * as React from "react";
import { cn } from "@/lib/utils";

/**
 * 管理后台 v2 页面头（设计文档 §4.2）。
 * `title` 与 `document.title` 同源；`purpose` 一句话说清这页解决什么问题；
 * `actions` 最多放 1 个主按钮（`Button` 默认 variant），其余用 outline/ghost ——
 * 这是调用方约定，组件不偷偷改写调用方给的按钮，只负责布局与插槽。
 */
export interface PageHeaderProps {
  readonly title: React.ReactNode;
  readonly purpose?: React.ReactNode;
  readonly badges?: React.ReactNode;
  /** 主操作最多 1 个 primary，其余 outline/ghost。 */
  readonly actions?: React.ReactNode;
  /** LastUpdated / StateBadge 等元信息插槽。 */
  readonly lastUpdated?: React.ReactNode;
  /** 页面级 Tabs（通常传 `<PageTabs ... />`）。 */
  readonly tabs?: React.ReactNode;
  readonly className?: string;
}

export function PageHeader({
  title,
  purpose,
  badges,
  actions,
  lastUpdated,
  tabs,
  className,
}: PageHeaderProps) {
  const hasMeta = Boolean(actions || lastUpdated);
  return (
    <header
      data-slot="page-header"
      className={cn("space-y-3 border-b border-border pb-3", className)}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-xl font-semibold tracking-tight text-foreground">{title}</h1>
            {badges ? (
              <div data-slot="page-header-badges" className="flex flex-wrap items-center gap-1.5">
                {badges}
              </div>
            ) : null}
          </div>
          {purpose ? (
            <p data-slot="page-header-purpose" className="max-w-3xl text-sm text-muted-foreground">
              {purpose}
            </p>
          ) : null}
        </div>
        {hasMeta ? (
          <div
            data-slot="page-header-meta"
            className="flex flex-wrap items-center justify-end gap-2"
          >
            {lastUpdated}
            {actions}
          </div>
        ) : null}
      </div>
      {tabs ? (
        <div data-slot="page-header-tabs" className="min-w-0">
          {tabs}
        </div>
      ) : null}
    </header>
  );
}
