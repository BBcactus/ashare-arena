import { Link } from "react-router";
import { FileQuestion } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ADMIN_V2_BASE } from "../../paths";
import { StatePage } from "../../ui/state-page";

/**
 * admin-v2 404 页（T0.3）：在壳体 `AdminShell` 内渲染（受守卫保护）。
 */
export function NotFoundPage() {
  return (
    <StatePage
      icon={FileQuestion}
      title="页面不存在"
      description="这个地址没有对应的管理后台页面，可能链接已失效。"
      actions={
        <Button asChild>
          <Link to={ADMIN_V2_BASE}>回运行总览</Link>
        </Button>
      }
    />
  );
}

export default NotFoundPage;
