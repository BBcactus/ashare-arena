import { useNavigate } from "react-router-dom";

import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { useIndexSnapshot } from "@/lib/queries";
import { formatBeijingMonthDay } from "@/lib/time";
import { cn } from "@/lib/utils";

/** 顶栏指数带：6 个 A 股指数，点位在宽屏才显示，点击回行情首页。 */
export function IndexTicker() {
  const navigate = useNavigate();
  const indexes = useIndexSnapshot().data?.fact?.indexes ?? [];

  return (
    <div className="flex min-w-0 items-center gap-3 overflow-hidden">
      {indexes.map((item) => (
        <button
          key={item.key}
          type="button"
          onClick={() => navigate("/market")}
          title={item.as_of ? `数据日 ${item.as_of}` : item.name}
          className="flex shrink-0 items-baseline gap-1.5 rounded px-1 text-xs hover:bg-muted/60"
        >
          <span className="text-muted-foreground">{item.name}</span>
          {item.as_of ? (
            <span
              className={cn(
                "text-[10px]",
                item.stale ? "text-muted-foreground/80" : "text-muted-foreground/60"
              )}
            >
              截至 {formatBeijingMonthDay(item.as_of)}
            </span>
          ) : null}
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
