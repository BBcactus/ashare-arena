import type { ReactNode } from "react";

import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { cn } from "@/lib/utils";

interface DataCardRow {
  /** A stock can appear on multiple lists (for example primary and secondary LHB). */
  id?: string;
  code: string;
  title: ReactNode;
  fields: { label: string; value: ReactNode; className?: string }[];
  /** Extra controls (for example a "process" button); callers stop propagation. */
  actions?: ReactNode;
}

/** Mobile counterpart to market tables; callers own data and query states. */
export function MobileDataCards({ rows, onSelect }: {
  rows: DataCardRow[];
  onSelect: (code: string) => void;
}) {
  return (
    <div className="space-y-3 sm:hidden">
      {rows.map((row) => (
        <Card
          key={row.id ?? row.code}
          role="button"
          tabIndex={0}
          aria-label={`查看 ${row.code} 详情`}
          className="cursor-pointer transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => onSelect(row.code)}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              onSelect(row.code);
            }
          }}
        >
          <CardHeader>
            <CardTitle className="flex flex-wrap items-center gap-2 break-words text-sm">
              <span className="font-mono text-xs text-muted-foreground">{row.code}</span>
              {row.title}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <dl className="space-y-2 text-sm">
              {row.fields.map((field) => (
                <div key={field.label} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-3">
                  <dt className="text-muted-foreground">{field.label}</dt>
                  <dd className={cn("break-words text-right tabular-nums", field.className)}>{field.value}</dd>
                </div>
              ))}
            </dl>
            {row.actions ? (
              <div className="mt-3 flex justify-end">{row.actions}</div>
            ) : null}
          </CardContent>
        </Card>
      ))}
    </div>
  );
}
