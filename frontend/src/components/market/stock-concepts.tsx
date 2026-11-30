import { useState } from "react";

import { Badge, chipClass } from "@/components/ui/badge";
import type { StockProfileConcept } from "@/lib/types";

const CONCEPT_PREVIEW_LIMIT = 10;

export function StockConcepts({
  concepts,
  conceptCount,
}: {
  concepts?: StockProfileConcept[] | null;
  conceptCount?: number | null;
}) {
  const [expanded, setExpanded] = useState(false);
  if (!concepts?.length) return null;

  const preview = concepts.slice(0, CONCEPT_PREVIEW_LIMIT);
  const visible = expanded ? concepts : preview;
  const hiddenCount = concepts.length - preview.length;
  const count = conceptCount ?? concepts.length;

  return (
    <div className="flex items-start justify-between gap-2">
      <span className="shrink-0 pt-0.5 text-xs text-muted-foreground">概念板块</span>
      <div className="flex min-w-0 flex-wrap justify-end gap-1">
        {visible.map((concept) => (
          <Badge
            key={concept.board_code}
            variant="outline"
            className={`${chipClass} ${concept.dynamic ? "border-dashed text-muted-foreground" : ""}`}
            title={concept.dynamic ? "动态概念" : undefined}
          >
            {concept.board_name}
          </Badge>
        ))}
        {!expanded && hiddenCount > 0 ? (
          <button
            type="button"
            className="px-1 text-xs text-muted-foreground hover:text-foreground"
            onClick={() => setExpanded(true)}
            aria-expanded={false}
          >
            +{hiddenCount} 展开
          </button>
        ) : null}
        {expanded && hiddenCount > 0 ? (
          <button
            type="button"
            className="px-1 text-xs text-muted-foreground hover:text-foreground"
            onClick={() => setExpanded(false)}
            aria-expanded={true}
          >
            收起
          </button>
        ) : null}
        <span className="ml-1 shrink-0 pt-0.5 text-xs text-muted-foreground">共 {count}</span>
      </div>
    </div>
  );
}
