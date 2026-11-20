import { useEffect, useState } from "react";

/** 秒级时钟（北京时间，等宽数字）。 */
export function MarketClock() {
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const time = now.toLocaleTimeString("zh-CN", {
    hour12: false,
    timeZone: "Asia/Shanghai",
  });

  return (
    <span className="num text-xs text-muted-foreground tabular-nums" title="北京时间">
      {time}
    </span>
  );
}
