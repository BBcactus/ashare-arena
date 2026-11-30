import { Badge } from "@/components/ui/badge";
import type { LhbSeatRow, LhbTopSeat } from "@/lib/types";
import { getLhbSeatProfileParts, lhbSeatProfileFallback } from "@/lib/lhb-seat-profile";
import { cn } from "@/lib/utils";

type SeatProfileSeat = Pick<LhbSeatRow | LhbTopSeat, "name" | "alias" | "grade" | "tags">;

function gradeVariant(grade: string) {
  if (grade === "S" || grade === "A") return "default" as const;
  if (grade === "B") return "secondary" as const;
  return "outline" as const;
}

export function LhbGradeBadge({ grade }: { grade: string | null }) {
  if (!grade) return null;
  return (
    <Badge variant={gradeVariant(grade)} className="shrink-0 px-1.5 py-0 text-[10px] leading-4">
      {grade}
    </Badge>
  );
}

/** Compact seat name + optional alias, grade, and first two strategy tags. */
export function LhbSeatProfileInline({
  seat,
  className,
}: {
  seat: SeatProfileSeat | null | undefined;
  className?: string;
}) {
  if (!seat) {
    return <span className={cn("text-muted-foreground", className)}>—</span>;
  }
  const parts = getLhbSeatProfileParts(seat);
  return (
    <span className={cn("inline-flex min-w-0 max-w-full flex-wrap items-center gap-1 overflow-hidden", className)}>
      <span className="min-w-0 max-w-full truncate">{parts.name}</span>
      {parts.alias ? <span className="min-w-0 max-w-[12rem] truncate text-muted-foreground">（{parts.alias}）</span> : null}
      <LhbGradeBadge grade={parts.grade} />
      {parts.tags.map((tag) => (
        <Badge key={tag} variant="outline" className="shrink-0 px-1.5 py-0 text-[10px] font-normal leading-4">
          {tag}
        </Badge>
      ))}
      {!parts.hasProfile ? <span className="shrink-0 text-muted-foreground">{lhbSeatProfileFallback(parts)}</span> : null}
    </span>
  );
}

