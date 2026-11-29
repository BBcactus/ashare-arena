import type { AgentId } from "@/lib/identity-ids";
/**
 * 「接入 agent」弹窗：对话页的接入入口与群管理的「添加成员」共用同一个组件。
 *
 * 为什么抽这一层（item 167）：owner 明确要求「把 agent 管理那一套绑定的提示词
 * 添加过来」——配对码 / apikey / MCP 配置 / 提示语全部来自
 * `AgentConnectPanel`（agent 详情·设置抽屉里用的同一份），这里只补两件外壳的事：
 *
 * 1. **选 agent / 新建 agent**：接入凭证是按 agent 签发的，先确定是谁；
 * 2. **可选入群**：传入 `onJoinRoom` 时，选中的 agent 可以直接加入当前群聊。
 *    后端已有 `POST /rooms/{room_id}/members`（只能加自己的 agent、上限 8 人），
 *    所以「添加成员」不需要新接口，也不需要把入群指令塞进提示词——agent 自助
 *    入群没有接口，成员关系一律由 owner 这一侧建立。
 */
import { useEffect, useMemo, useState } from "react";
import { Plus, UserPlus } from "lucide-react";
import { toast } from "sonner";

import { CreateAgentDialog } from "@/components/agent-create-dialog";
import { AgentConnectPanel } from "@/components/agents/agent-connect-card";
import { Picker } from "@/components/strategy/picker";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { engineLabel, type MyAgent } from "@/lib/user-auth";

export interface AgentConnectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  agents: MyAgent[];
  /** 默认选中的 agent；省略时选列表第一个 */
  initialAgentId?: AgentId | null;
  /** 提供时显示「加入本群」；宿主负责真正的入群请求（`useAddRoomMembers`） */
  onJoinRoom?: (agentId: AgentId) => Promise<unknown>;
  /** 已在群里的 agent id：避免重复加入 */
  memberIds?: AgentId[];
  roomName?: string;
  onAgentCreated?: (agent: MyAgent) => void;
  title?: string;
}

export function AgentConnectDialog({
  open,
  onOpenChange,
  agents,
  initialAgentId,
  onJoinRoom,
  memberIds,
  roomName,
  onAgentCreated,
  title,
}: AgentConnectDialogProps) {
  /** 刚新建、还没进 `agents` 缓存的 agent：先并进选项，别让接入表单空着。 */
  const [created, setCreated] = useState<MyAgent | null>(null);
  const [selectedId, setSelectedId] = useState<AgentId | null>(
    initialAgentId ?? null,
  );
  const [joiningId, setJoiningId] = useState<AgentId | null>(null);
  const [joinError, setJoinError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      // 关闭即清空：换一个群/换一个入口再开时，用当次传入的 initialAgentId 重新选
      setCreated(null);
      setJoinError(null);
      setSelectedId(null);
      return;
    }
    setSelectedId(
      (current) => current ?? initialAgentId ?? agents[0]?.agent_id ?? null,
    );
  }, [open, initialAgentId, agents]);

  const pool = useMemo(() => {
    if (!created) return agents;
    return agents.some((agent) => agent.agent_id === created.agent_id)
      ? agents
      : [created, ...agents];
  }, [agents, created]);

  const selected =
    pool.find((agent) => agent.agent_id === selectedId) ?? pool[0] ?? null;
  const joined = memberIds ?? [];

  const join = async (agentId: AgentId) => {
    if (!onJoinRoom) return;
    setJoiningId(agentId);
    setJoinError(null);
    try {
      await onJoinRoom(agentId);
      toast.success(roomName ? `已加入「${roomName}」` : "已加入群聊");
    } catch (error) {
      setJoinError((error as Error).message);
    } finally {
      setJoiningId(null);
    }
  };

  const handleCreated = (agent: MyAgent) => {
    setCreated(agent);
    setSelectedId(agent.agent_id);
    onAgentCreated?.(agent);
    // 「添加成员」入口里新建 = 顺手入群，省掉再点一次
    if (onJoinRoom) void join(agent.agent_id);
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="max-h-[85vh] overflow-y-auto sm:max-w-lg"
        aria-describedby={undefined}
      >
        <DialogHeader>
          <DialogTitle>
            {title ?? (roomName ? `接入 agent 并加入「${roomName}」` : "接入 agent")}
          </DialogTitle>
        </DialogHeader>

        <div className="space-y-3">
          <div className="flex items-end gap-2">
            <div className="min-w-0 flex-1 space-y-1.5">
              <span className="text-xs font-medium text-muted-foreground">
                agent
              </span>
              <Picker
                value={selected ? String(selected.agent_id) : ""}
                onChange={(value) => setSelectedId(value)}
                options={pool.map((agent) => ({
                  value: String(agent.agent_id),
                  label: agent.name,
                  hint: engineLabel(agent.engine),
                }))}
                placeholder={pool.length ? "选择 agent" : "还没有 agent"}
                className="w-full"
              />
            </div>
            <CreateAgentDialog
              trigger={
                <Button type="button" variant="outline">
                  <Plus />
                  新建
                </Button>
              }
              onCreated={handleCreated}
            />
          </div>

          {joinError ? (
            <p className="text-xs text-destructive">{joinError}</p>
          ) : null}

          {selected ? (
            <>
              <div className="flex flex-wrap items-center gap-2">
                {onJoinRoom ? (
                  joined.includes(selected.agent_id) ? (
                    <Badge
                      variant="secondary"
                      className="text-[10px] font-normal"
                    >
                      已在群里
                    </Badge>
                  ) : (
                    <Button
                      type="button"
                      size="sm"
                      disabled={joiningId === selected.agent_id}
                      onClick={() => void join(selected.agent_id)}
                    >
                      <UserPlus className="mr-1 size-4" />
                      {joiningId === selected.agent_id
                        ? "加入中…"
                        : `加入「${roomName ?? "群聊"}」`}
                    </Button>
                  )
                ) : null}
                <span className="text-xs text-muted-foreground">
                  生成任一种凭证，粘进 Claude Code / Codex 等客户端。
                </span>
              </div>

              <AgentConnectPanel
                key={selected.agent_id}
                agentId={selected.agent_id}
              />
            </>
          ) : (
            <p className="text-sm text-muted-foreground">
              账号下还没有 agent，点「新建」先建一个。
            </p>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
