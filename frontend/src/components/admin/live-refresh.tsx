import { formatBeijingTime } from "@/lib/time";

/** 后台配置类页面可见时的自动刷新间隔：10s，够快发现其他页面/管理员的改动，又不给后端压力。 */
export const LIVE_REFRESH_INTERVAL_MS = 10_000;

/**
 * 配置中心 / 数据接口页共用的实时刷新策略。
 *
 * - 页面可见时按 `intervalMs` 轮询；标签页隐藏（`visibilityState !== "visible"`）返回 false 暂停，
 *   切回后由 `refetchOnWindowFocus` 立即重取（全局默认关了 focus 重取，这里按页显式打开）；
 * - 断网恢复也重取；mutation 成功后各页仍会主动 invalidate 对应 queryKey 即时回显。
 */
export function liveRefreshOptions(intervalMs = LIVE_REFRESH_INTERVAL_MS) {
  return {
    refetchInterval: () =>
      typeof document === "undefined" ||
      document.visibilityState === "visible"
        ? intervalMs
        : false,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  };
}

/**
 * 「上次更新 / 刷新状态」文字：让管理员知道眼前的数据是几秒前的，不是静态快照。
 * 用客户端拿到数据的时刻（query.dataUpdatedAt），不冒充后端数据的 as_of。
 */
export function LiveRefreshStatus({
  updatedAt,
  isFetching,
  isError = false,
}: {
  updatedAt: number;
  isFetching: boolean;
  isError?: boolean;
}) {
  const updatedLabel =
    updatedAt > 0
      ? `上次更新 ${formatBeijingTime(new Date(updatedAt).toISOString(), { seconds: true })}`
      : "尚未更新";
  return (
    <span
      role="status"
      aria-live="polite"
      className="text-xs text-muted-foreground tabular-nums"
      title={`每 ${Math.round(LIVE_REFRESH_INTERVAL_MS / 1000)} 秒自动刷新；页面切到后台时暂停，切回立即刷新`}
    >
      {updatedLabel}
      {isFetching ? " · 更新中…" : ""}
      {isError ? (
        <span className="ml-1.5 text-destructive">刷新失败</span>
      ) : null}
    </span>
  );
}
