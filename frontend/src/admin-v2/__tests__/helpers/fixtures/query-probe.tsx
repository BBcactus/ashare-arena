import { useQuery } from "@tanstack/react-query";
import { useLocation } from "react-router";
import { ADMIN_V2_BASE } from "@/admin-v2/paths";

export interface QueryProbeProps {
  readonly queryKey: readonly unknown[];
}

/**
 * SSR helper 自测探针：同时走 `@/` 解析、`.tsx` 转译、`react-router` 位置、
 * 假 `@tanstack/react-query`（按 queryKey 读预置结果）。
 */
export function QueryProbe({ queryKey }: QueryProbeProps) {
  const location = useLocation();
  const { data } = useQuery({ queryKey, queryFn: async () => null });
  return (
    <div data-testid="query-probe">
      {`${location.pathname}|${ADMIN_V2_BASE}|${String(data)}`}
    </div>
  );
}
