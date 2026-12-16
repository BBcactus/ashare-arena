import type { AgentId } from "@/lib/identity-ids";
import { useState } from "react";
import { useNavigate, useSearchParams } from "react-router";

import { DisciplinePanel } from "@/components/agents/discipline-panel";
import { AgentMemoryGraphPanel } from "@/components/agents/agent-memory-graph";
import { AgentSessionRecall } from "@/components/agents/agent-session-recall";
import { AgentRecordSheet } from "@/components/agents/agent-record-sheet";
import {
  MemoryFilesCard,
  MemoryFilePreviewContent,
} from "@/components/agents/agent-memory-details";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { resolveMemoryStatus, resolveMemoryView } from "@/lib/agent-tabs";
import { ownerMemoryGraphClient } from "@/lib/memory-graph-client";
import { useAgentMemoryFile, useAgentMemoryFiles } from "@/lib/user-queries";
import type { AgentMemoryFile } from "@/lib/user-auth";

/** 记忆文件列表 + 预览抽屉；图谱视图在同一个内层 tab 里切过去。 */
function MemoryFiles({ agentId }: { agentId: AgentId }) {
  const query = useAgentMemoryFiles(agentId);
  const [selection, setSelection] = useState<{ agentId: AgentId; file: AgentMemoryFile } | null>(
    null
  );
  const selected = selection?.agentId === agentId ? selection.file : null;
  const preview = useAgentMemoryFile(agentId, selected?.path ?? null);
  return (
    <>
      <MemoryFilesCard
        items={query.data?.items}
        loading={query.isLoading}
        error={query.error}
        onRetry={() => {
          void query.refetch();
        }}
        onPreview={(file) => setSelection({ agentId, file })}
      />
      <AgentRecordSheet
        open={selected != null}
        onOpenChange={(open) => {
          if (!open) setSelection(null);
        }}
        title={selected?.path ?? "记忆文件"}
        time={preview.data?.updated_at ?? selected?.updated_at}
        timeLabel="快照更新 "
        badges={<Badge variant="outline">记忆文件</Badge>}
      >
        <MemoryFilePreviewContent
          file={preview.data}
          loading={preview.isLoading}
          error={preview.error}
          onRetry={() => {
            void preview.refetch();
          }}
        />
      </AgentRecordSheet>
    </>
  );
}

/**
 * 「记忆」tab 的内层结构：记忆文件（原文）/ 图谱（互引网络 + 标签墙 + 列表）/
 * 会话回忆（按原话检索双方可见消息 + 后台会话摘要）。
 *
 * 两个视图都进 URL（`?tab=memory&view=files|graph&status=active`），点开主题跳到
 * 独立详情页再返回时，视图与状态筛选都还原。立场 / 计划 / 议程已经拆到「动态」与
 * 「月历」，这里只放知识资产。
 */
export function AgentMemoryTab({ agentId }: { agentId: AgentId }) {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const view = resolveMemoryView(searchParams.get("view"));
  const status = resolveMemoryStatus(searchParams.get("status"));

  const changeView = (next: string) => {
    const params = new URLSearchParams(searchParams);
    params.set("tab", "memory");
    if (next === "files") params.delete("view");
    else params.set("view", next);
    setSearchParams(params);
  };

  const changeStatus = (next: string | null) => {
    const params = new URLSearchParams(searchParams);
    params.set("tab", "memory");
    if (next) params.set("status", next);
    else params.delete("status");
    setSearchParams(params);
  };

  const openTopic = (slug: string) => {
    const params = new URLSearchParams({ tab: "memory", view: "graph" });
    if (status) params.set("status", status);
    navigate(`/me/agents/${agentId}/memory/topic/${encodeURIComponent(slug)}?${params.toString()}`);
  };

  return (
    <Tabs value={view} onValueChange={changeView} className="space-y-3">
      <TabsList>
        <TabsTrigger value="files">记忆文件</TabsTrigger>
        <TabsTrigger value="graph">图谱</TabsTrigger>
        <TabsTrigger value="discipline">纪律与习惯</TabsTrigger>
        <TabsTrigger value="recall">会话回忆</TabsTrigger>
      </TabsList>
      <TabsContent value="files">
        <MemoryFiles agentId={agentId} />
      </TabsContent>
      <TabsContent value="graph">
        <AgentMemoryGraphPanel
          agentId={agentId}
          client={ownerMemoryGraphClient}
          status={status}
          onStatusChange={changeStatus}
          onOpenTopic={openTopic}
        />
      </TabsContent>
      <TabsContent value="discipline">
        <DisciplinePanel agentId={agentId} />
      </TabsContent>
      <TabsContent value="recall">
        <AgentSessionRecall agentId={agentId} />
      </TabsContent>
    </Tabs>
  );
}
