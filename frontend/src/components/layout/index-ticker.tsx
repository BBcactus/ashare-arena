import { ErrorState } from "@/components/market/data-state";
import { useNavigate } from "react-router-dom";

import { IndexTickerContent } from "./index-ticker-content";
import { useIndexSnapshot } from "@/lib/queries";

/** 顶栏指数带：6 个 A 股指数，点位在宽屏才显示，点击回行情首页。 */
export function IndexTicker() {
  const navigate = useNavigate();
  const query = useIndexSnapshot();
  if (query.isError) return <ErrorState message={query.error?.message} onRetry={() => void query.refetch()} inline />;
  const indexes = query.data?.fact?.indexes ?? [];

  return <IndexTickerContent indexes={indexes} onNavigate={() => navigate("/market")} />;
}
