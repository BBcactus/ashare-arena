import { Link, useParams } from "react-router";
import { ChevronLeft } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { AgentMemoryTopicPage } from "@/pages/AgentMemoryTopicPage";
import { isIdentityId } from "@/lib/identity-ids";

import { v2Path } from "../../paths";
import { PageHeader } from "../../ui/page-header";
import { ErrorState } from "../../ui/states";

/**
 * 记忆主题详情（admin-v2 T3.5，parity #10）。
 *
 * 渲染共用 `AgentMemoryTopicPage`（记忆图谱 tab 点主题名进来的同一页），**不改共用文件**；
 * v2 只负责壳与返回链：
 * - 合法 agent：不另起 `PageHeader`，避免和共用页自己的标题出现两个 `h1`；只加一行
 *   「返回 Agent 详情」（`/admin-v2/agents/:agentId?tab=memory`），主题内容原样渲染。
 * - 非法 agent：不进共用页（免得拿无效 id 发请求），给 v2 标题 + 返回 Agent 管理 + 错误态。
 *
 * T5.1 收口：共用页按当前 pathname 前缀（`/admin/...` 或 `/admin-v2/...`）选取数通道，
 * 内部返回/主题间链接也跟随前缀生成，因此从旧 `/admin/agents/:id/memory/topic/:slug`
 * 进来后仍落在 v2 路由表内；本包装的「返回 Agent 详情」用 `v2Path` 跟随当前 base。
 */
export default function MemoryTopicWrapper() {
  const params = useParams<{ agentId?: string }>();
  const agentId = params.agentId ?? "";

  if (!isIdentityId(agentId)) {
    return (
      <div className="space-y-4" data-slot="memory-topic-page">
        <PageHeader
          title="记忆主题"
          actions={
            <Button asChild variant="ghost" size="sm">
              <Link to={v2Path("agents")}>返回 Agent 管理</Link>
            </Button>
          }
        />
        <Card>
          <CardContent>
            <ErrorState inline message="Agent 编号无效。" />
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-3" data-slot="memory-topic-page">
      <div>
        <Button asChild variant="ghost" size="sm">
          <Link to={v2Path("agent-detail", { agentId }, { tab: "memory" })}>
            <ChevronLeft />
            返回 Agent 详情
          </Link>
        </Button>
      </div>
      <AgentMemoryTopicPage />
    </div>
  );
}
