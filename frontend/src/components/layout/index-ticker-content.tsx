import { changeClass, formatPrice, formatRatioPct } from "../../lib/format.ts";

interface TickerIndex {
  key: string;
  name: string;
  price: string | number | null;
  change_pct: string | number | null;
}

/** 两组等宽内容首尾相接；副本不进入键盘和读屏导航。 */
export function IndexTickerContent({ indexes, onNavigate }: {
  indexes: TickerIndex[];
  onNavigate: () => void;
}) {
  return (
    <div className="index-ticker min-w-0 flex-1 overflow-hidden" aria-label="市场指数">
      <div className="index-ticker-track flex w-max">
        {[false, true].map((duplicate) => (
          <div key={String(duplicate)} className="index-ticker-group flex shrink-0 items-center gap-3 pr-3" aria-hidden={duplicate || undefined}>
            {indexes.map((item) => (
              <button
                key={item.key}
                type="button"
                tabIndex={duplicate ? -1 : undefined}
                onClick={onNavigate}
                title={item.name}
                className="flex min-h-6 shrink-0 items-baseline gap-1.5 whitespace-nowrap rounded px-1 py-1 text-xs hover:bg-muted/60"
              >
                <span className="text-muted-foreground">{item.name}</span>
                <span className="hidden tabular-nums min-[1700px]:inline">{formatPrice(item.price)}</span>
                <span className={`tabular-nums ${changeClass(item.change_pct)}`}>
                  {item.change_pct === null ? "-" : formatRatioPct(item.change_pct)}
                </span>
              </button>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}
