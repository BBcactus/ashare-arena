import { ErrorState } from "@/components/market/data-state";
import { useNavigate } from "react-router-dom";

import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { useIndexSnapshot } from "@/lib/queries";
import { cn } from "@/lib/utils";

/** 顶栏指数带：6 个 A 股指数，点位在宽屏才显示，点击回行情首页。 */
export function IndexTicker() {
  const navigate = useNavigate();
  const query = useIndexSnapshot();
  if (query.isError) return <ErrorState message={query.error?.message} onRetry={() => void query.refetch()} inline />;
  const indexes = query.data?.fact?.indexes ?? [];

  return (
    <div className="flex min-w-0 items-center gap-3 overflow-hidden">
      {indexes.map((item) => (
        <button
          key={item.key}
          type="button"
          onClick={() => navigate("/market")}
          title={item.name}
          className="flex shrink-0 items-baseline gap-1.5 rounded px-1 text-xs hover:bg-muted/60"
        >
          <span className="text-muted-foreground">{item.name}</span>
          <span className="num hidden tabular-nums min-[1700px]:inline">
            {formatPrice(item.price)}
          </span>
          <span
            className={cn(
              "num tabular-nums",
              changeClass(item.change_pct)
            )}
          >
            {item.change_pct === null ? "-" : formatRatioPct(item.change_pct)}
          </span>
        </button>
      ))}
    </div>
  );
}
