import { useEffect, useState } from "react";
import { formatBeijingTime } from "@/lib/time";

/** 秒级时钟（北京时间，等宽数字）。 */
export function MarketClock() {
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  // 秒级时钟：走统一时间出口，不在这里另写一份时区转换
  const time = formatBeijingTime(now.toISOString(), { seconds: true });

  return (
    <span className="num text-xs text-muted-foreground tabular-nums" title="北京时间">
      {time}
    </span>
  );
}
