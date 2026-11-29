import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { chipClass } from "@/components/ui/badge";
import { useAuthStore } from "@/lib/auth-storage";
import { fetchCalendar } from "@/lib/calendar-api";
import { cn } from "@/lib/utils";

interface BeijingParts {
  date: string;
  minutes: number;
}

/** 用 Intl 取北京时间，避免依赖本机时区。 */
function beijingNow(): BeijingParts {
  const now = new Date();
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(now);
  const pick = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  const hour = Number(pick("hour")) % 24;
  const minute = Number(pick("minute"));
  return {
    date: `${pick("year")}-${pick("month")}-${pick("day")}`,
    minutes: hour * 60 + minute,
  };
}

/** 交易时段（与 backend/app/shared/kernel/time.py 的常量一致）。 */
export function sessionOf(minutes: number): { label: string; tone: "open" | "break" | "closed" } {
  if (minutes < 9 * 60 + 15) return { label: "盘前", tone: "closed" };
  if (minutes < 9 * 60 + 30) return { label: "集合竞价", tone: "open" };
  if (minutes < 11 * 60 + 30) return { label: "上午盘", tone: "open" };
  if (minutes < 13 * 60) return { label: "午休", tone: "break" };
  if (minutes < 15 * 60) return { label: "下午盘", tone: "open" };
  return { label: "收盘后", tone: "closed" };
}

/**
 * 今天是否交易日：问 `/calendar` 今天那一格（周末 + 节假日都由后端交易日历判定）。
 *
 * 未知（未登录 / 加载中 / 请求失败）返回 `null`，调用方回落到纯时间逻辑——顶栏不能
 * 因为一次读接口挂了就不显示。交易日状态一天只变一次，缓存久一点，别每页导航都拉。
 */
function useIsTradingDay(date: string): boolean | null {
  const token = useAuthStore((state) => state.token);
  const { data } = useQuery({
    queryKey: ["user", "calendar", "trading-day", date],
    queryFn: () => fetchCalendar(date, date, null),
    enabled: Boolean(token),
    retry: false,
    staleTime: 12 * 60 * 60 * 1000,
    refetchOnWindowFocus: false,
  });
  return data?.days.find((day) => day.date === date)?.is_trading_day ?? null;
}

/** 顶栏交易日期 + 时段。非交易日显示「休市」，交易日照旧按时段标注。 */
export function MarketSession() {
  const [parts, setParts] = useState<BeijingParts>(() => beijingNow());
  const isTradingDay = useIsTradingDay(parts.date);

  useEffect(() => {
    const timer = window.setInterval(() => setParts(beijingNow()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const session =
    isTradingDay === false
      ? { label: "休市", tone: "closed" as const }
      : sessionOf(parts.minutes);

  return (
    <span className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
      <span className="tabular-nums">{parts.date}</span>
      <span
        className={cn(
          "rounded-full",
          chipClass,
          session.tone === "open" && "bg-up/10 text-up",
          session.tone === "break" && "bg-muted text-muted-foreground",
          session.tone === "closed" && "bg-muted text-muted-foreground"
        )}
      >
        {session.label}
      </span>
    </span>
  );
}
