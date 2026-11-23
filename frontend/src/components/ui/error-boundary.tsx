import { AlertTriangle } from "lucide-react";
import { Component, type ErrorInfo, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";

interface ErrorBoundaryProps {
  children: ReactNode;
  /** 出错时展示的标题，默认「这个页面出错了」。 */
  title?: string;
}

interface ErrorBoundaryState {
  error: Error | null;
}

/**
 * 页面级错误边界：渲染异常落到中文错误卡片 + 重试，而不是整页白屏。
 *
 * 用法：在布局里包住 `<Outlet />` 并传 `key={pathname}`——切路由时边界随 key
 * 重建，不会把上一页的错误状态带过去（否则换页后还是那张错误卡）。
 *
 * 只兜渲染阶段的异常；接口失败仍由页面自己的 `ErrorState` 处理。
 */
export class ErrorBoundary extends Component<
  ErrorBoundaryProps,
  ErrorBoundaryState
> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("[ErrorBoundary] 页面渲染异常", error, info.componentStack);
  }

  private reset = () => this.setState({ error: null });

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <Card>
        <CardContent className="flex flex-col items-start gap-3 py-10">
          <div className="flex items-center gap-2 text-sm font-medium">
            <AlertTriangle className="size-4 text-destructive" />
            {this.props.title ?? "这个页面出错了"}
          </div>
          <p className="text-sm text-muted-foreground">
            渲染中断了，可以重试；反复出现就把下面的报错发给管理员。
          </p>
          <pre className="max-h-40 w-full overflow-auto rounded-md bg-muted p-3 text-xs text-muted-foreground">
            {error.message}
          </pre>
          <Button variant="outline" size="sm" onClick={this.reset}>
            重试
          </Button>
        </CardContent>
      </Card>
    );
  }
}
