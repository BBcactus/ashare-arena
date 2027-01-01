import { ErrorState } from "@/components/market/data-state";
import { Navigate, Outlet, useLocation } from "react-router";

import { Skeleton } from "@/components/ui/skeleton";
import { useAuthStore } from "@/lib/auth-storage";
import { useUserMe } from "@/lib/user-queries";

/**
 * 用户路由守卫：没登录 → 去 `/login`（记住来路）；token 失效 → 清态再回去。
 * 只有交互页（对话 / 自选 / 大赛 / 我的）要登录，行情页保持公开可看。
 */
export function RequireUser() {
  const token = useAuthStore((state) => state.token);
  const clearLocal = useAuthStore((state) => state.clearLocal);
  const location = useLocation();
  const query = useUserMe();

  if (!token) {
    return (
      <Navigate to="/login" replace state={{ from: location.pathname }} />
    );
  }

  if (query.isLoading) {
    return (
      <div className="space-y-3 py-6">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32 w-full" />
      </div>
    );
  }

  if (query.isError) {
    // 凭证问题（401）已经在 api.ts 里清了 token，这里再兜一次导航
    if (location.pathname !== "/login") {
      const message = (query.error as Error).message;
      if (message.includes("登录") || message.includes("凭证")) {
        clearLocal();
        return (
          <Navigate to="/login" replace state={{ from: location.pathname }} />
        );
      }
    }
    return (
      <ErrorState message={`无法确认登录状态：${query.error.message}`} onRetry={() => void query.refetch()} />
    );
  }

  return <Outlet />;
}
