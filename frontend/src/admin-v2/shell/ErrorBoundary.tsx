import { Component, type ErrorInfo, type ReactNode } from "react";
import { Link } from "react-router";
import { RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ADMIN_V2_BASE } from "../paths";
import { sanitizeErrorSummary } from "./error-summary";

/**
 * 页面级错误边界与兜底页（T0.2）。
 *
 * 边界放在 AdminShell 的 `<main>` 里、只包 `<Outlet/>`：单页渲染崩溃时侧栏/顶栏仍可点。
 * 兜底页只显示清洗后的摘要，不显示堆栈 / 内部路径；开发期 console.error 由边界保留。
 */

export interface RouteErrorPageProps {
  readonly error: unknown;
  readonly onRetry?: () => void;
}

export function RouteErrorPage({ error, onRetry }: RouteErrorPageProps) {
  const summary = sanitizeErrorSummary(error);
  const handleRetry =
    onRetry ??
    (() => {
      window.location.reload();
    });
  return (
    <div
      role="alert"
      className="flex min-h-[60vh] flex-col items-center justify-center gap-4 px-4 py-12 text-center"
    >
      <div className="space-y-2">
        <h1 className="text-xl font-semibold tracking-tight">这个页面出错了</h1>
        <p className="mx-auto max-w-md break-words text-sm text-muted-foreground">{summary}</p>
      </div>
      <div className="flex flex-wrap items-center justify-center gap-2">
        <Button type="button" onClick={handleRetry}>
          <RotateCcw className="size-4" aria-hidden="true" />
          重试
        </Button>
        <Button asChild variant="outline">
          <Link to={ADMIN_V2_BASE}>回运行总览</Link>
        </Button>
      </div>
    </div>
  );
}

export function routeErrorResetKeysChanged(
  previous: readonly unknown[] | undefined,
  next: readonly unknown[] | undefined,
): boolean {
  const a = previous ?? [];
  const b = next ?? [];
  if (a.length !== b.length) return true;
  return a.some((value, index) => !Object.is(value, b[index]));
}

export interface AdminRouteErrorBoundaryProps {
  readonly children?: ReactNode;
  /** 这些值变化时自动清掉错误状态（AdminShell 传 `[location.pathname, location.search]`）。 */
  readonly resetKeys?: readonly unknown[];
}

interface AdminRouteErrorBoundaryState {
  error: Error | null;
}

export class AdminRouteErrorBoundary extends Component<
  AdminRouteErrorBoundaryProps,
  AdminRouteErrorBoundaryState
> {
  state: AdminRouteErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: unknown): AdminRouteErrorBoundaryState {
    return {
      error:
        error instanceof Error
          ? error
          : new Error(typeof error === "string" ? error : "未知错误"),
    };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("[admin-v2] 页面渲染异常", error, info.componentStack);
  }

  componentDidUpdate(previousProps: AdminRouteErrorBoundaryProps): void {
    if (
      this.state.error &&
      routeErrorResetKeysChanged(previousProps.resetKeys, this.props.resetKeys)
    ) {
      this.setState({ error: null });
    }
  }

  render(): ReactNode {
    if (this.state.error) return <RouteErrorPage error={this.state.error} />;
    return this.props.children;
  }
}
