import { Link, useLocation } from "react-router";
import { ShieldAlert } from "lucide-react";
import { Button } from "@/components/ui/button";
import { adminPermissionLabel } from "../../api/permissions";
import { useAdminBase } from "../../shell/admin-base";
import { adminLoginPathFor } from "../../shell/guard-model";
import { StatePage } from "../../ui/state-page";
import { readAdminForbiddenState } from "./forbidden-state";

/**
 * 403 无权限页（T0.3）：壳外独立整屏。
 *
 * 守卫在 `/admin/me` 403 或路由权限点不足时跳到当前前缀下的 `/403`
 * （旧 `/admin/403`、v2 `/admin-v2/403`，不跳登录、不渲染业务内容），
 * 通过 `location.state` 传入所需权限点与原始路径。本页只展示提示与两个出口：
 * 回运行总览、重新登录为其它账号。
 */
export function ForbiddenPage() {
  const location = useLocation();
  const base = useAdminBase();
  const state = readAdminForbiddenState(location.state);
  const forbiddenForBase = `${base}/403`;
  const loginTo =
    state.from && state.from !== forbiddenForBase
      ? adminLoginPathFor(state.from)
      : `${base}/login`;

  return (
    <StatePage
      fullPage
      icon={ShieldAlert}
      title="当前管理员没有访问这个页面的权限"
      description="请回运行总览，或换一个有权限的管理员账号重新登录。"
      detail={
        state.permission ? (
          <p>
            需要权限点：{adminPermissionLabel(state.permission)}
            {adminPermissionLabel(state.permission) !== state.permission
              ? `（${state.permission}）`
              : null}
          </p>
        ) : null
      }
      actions={
        <>
          <Button asChild>
            <Link to={base}>回运行总览</Link>
          </Button>
          <Button asChild variant="outline">
            <Link to={loginTo}>重新登录为其它账号</Link>
          </Button>
        </>
      }
    />
  );
}

export default ForbiddenPage;
