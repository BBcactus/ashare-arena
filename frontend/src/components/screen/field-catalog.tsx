/**
 * 字段目录浏览器（design §7.3）：104 个可筛选字段按中文分类分组，搜索 + 阶段筛选，
 * P2 / 不可筛选置灰。点击一行把该字段加成一条条件；已在组里的字段打勾。
 *
 * 不自己开弹窗：它作为 manual 弹窗里「字段」视图，避免 375px 下叠两层遮罩。
 */
import { useMemo, useState } from "react";
import { Check, Search } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  CATALOG_PHASE_OPTIONS,
  fieldMetaLabel,
  filterCatalogFields,
  groupCatalogFields,
  phaseLabel,
  type CatalogPhase,
} from "@/lib/screen-catalog";
import { fieldUnavailableReason } from "@/lib/screen-conditions";
import type { ScreenFieldSpec } from "@/lib/screen-types";

export function FieldCatalog({
  fields,
  selected,
  onAdd,
}: {
  fields: ScreenFieldSpec[];
  /** 已加进当前条件组的字段名（显示勾）。 */
  selected: Set<string>;
  onAdd: (spec: ScreenFieldSpec) => void;
}) {
  const [keyword, setKeyword] = useState("");
  const [phase, setPhase] = useState<CatalogPhase>("all");

  const groups = useMemo(
    () => groupCatalogFields(filterCatalogFields(fields, keyword, phase)),
    [fields, keyword, phase],
  );
  const visibleCount = groups.reduce((sum, group) => sum + group.fields.length, 0);

  return (
    <div className="space-y-3">
      <div className="relative">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
        <Input
          type="search"
          aria-label="搜索字段"
          placeholder="搜索字段名或中文标签"
          className="h-8 pl-8 text-xs"
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
        />
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <SegmentedControl
          options={CATALOG_PHASE_OPTIONS}
          value={phase}
          onValueChange={(next) => setPhase(next)}
        />
        <span className="ml-auto text-[11px] text-muted-foreground">
          {visibleCount}/{fields.length}
        </span>
      </div>

      <ScrollArea className="h-[46vh] min-h-56 pr-2">
        {groups.length === 0 ? (
          <EmptyState message="没有匹配的字段" action={false} />
        ) : (
          <div className="space-y-4">
            {groups.map((group) => (
              <section key={group.key} className="space-y-1">
                <h4 className="sticky top-0 z-10 bg-background/95 py-1 text-xs font-medium text-muted-foreground backdrop-blur">
                  {group.label}
                  <span className="ml-1 font-normal">({group.fields.length})</span>
                </h4>
                {group.fields.map((spec) => {
                  const unavailable = fieldUnavailableReason(spec);
                  const picked = selected.has(spec.name);
                  return (
                    <Button
                      key={spec.name}
                      variant="ghost"
                      disabled={unavailable !== null}
                      onClick={() => onAdd(spec)}
                      className="h-auto w-full justify-start gap-2 px-2 py-1.5 text-left"
                      title={spec.description || spec.name}
                    >
                      <span className="flex min-w-0 flex-1 flex-col">
                        <span className="flex min-w-0 items-center gap-1.5">
                          <span className="truncate text-sm font-medium">{spec.label}</span>
                          <Badge
                            variant="outline"
                            className="shrink-0 px-1 py-0 text-[10px] font-normal text-muted-foreground"
                          >
                            {phaseLabel(spec.phase)}
                          </Badge>
                        </span>
                        <span className="truncate text-[11px] font-normal text-muted-foreground">
                          {spec.name} · {fieldMetaLabel(spec)}
                        </span>
                      </span>
                      {unavailable ? (
                        <span className="shrink-0 text-[11px] text-muted-foreground">
                          {unavailable}
                        </span>
                      ) : picked ? (
                        <Check className="size-3.5 shrink-0 text-primary" />
                      ) : null}
                    </Button>
                  );
                })}
              </section>
            ))}
          </div>
        )}
      </ScrollArea>
    </div>
  );
}
