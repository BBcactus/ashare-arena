import { Link } from "react-router";
import { RotateCcw, WifiOff } from "lucide-react";
import { Button } from "@/components/ui/button";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminErrorStatus } from "../../shell/guard-model";
import { useAdminBase } from "../../shell/admin-base";
import { StatePage } from "../../ui/state-page";

/**
 * 后台连接失败页（T0.3）：`/admin/me` 5xx / 断网 / 非预期空结果时整屏展示。
 *
 * 文案走 `adminErrorMessage`（5xx → 服务暂时不可用；断网 → 网络连接失败），
 * 动作区给「重试」（重新拉 `/admin/me`）与「重新登录」。
 */
export interface ConnectionErrorProps {
  readonly error?: unknown;
  readonly status?: number;
  readonly onRetry?: () => void;
}

export function ConnectionError({ error, status, onRetry }: ConnectionErrorProps) {
  const adminBase = useAdminBase();
  const resolvedStatus = status ?? (error !== undefined ? adminErrorStatus(error) : 0);
  const message =
    error !== undefined
      ? adminErrorMessage(error)
      : resolvedStatus >= 500
        ? "服务暂时不可用，请稍后重试"
        : "网络连接失败，请检查网络后重试";
  const handleRetry =
    onRetry ??
    (() => {
      window.location.reload();
    });

  return (
    <StatePage
      fullPage
      icon={WifiOff}
      title="后台连接失败"
      description={message}
      actions={
        <>
          <Button type="button" onClick={handleRetry}>
            <RotateCcw className="size-4" aria-hidden="true" />
            重试
          </Button>
          <Button asChild variant="outline">
            <Link to={`${adminBase}/login`}>重新登录</Link>
          </Button>
        </>
      }
    />
  );
}

export default ConnectionError;
