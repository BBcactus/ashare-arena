import type { AgentId } from "@/lib/identity-ids";
import { useAcpSessions } from "@/lib/agent-queries";
import { AcpSessionListBody } from "@/components/chat/acp-session-list";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

/**
 * `/resume` 的会话列表：时间 / 轮数 / 累计吞吐 / 首条摘要，点一行切回去。
 *
 * 列表只在打开时拉一次；切回成功由父级关掉弹窗并刷新消息——「切回去了」的反馈
 * 靠下一条消息接着上文自然出现，不再加一层成功提示。
 */
export function AcpSessionPicker({
  agentId,
  open,
  onOpenChange,
  onPick,
  picking = false,
}: {
  agentId: AgentId;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onPick: (sessionId: string) => void;
  picking?: boolean;
}) {
  const sessions = useAcpSessions(agentId, open);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>历史会话</DialogTitle>
          <DialogDescription>
            切回后下一轮从那段会话的上下文继续
          </DialogDescription>
        </DialogHeader>
        <AcpSessionListBody
          data={sessions.data}
          loading={sessions.isPending}
          error={sessions.isError ? (sessions.error as Error) : null}
          picking={picking}
          onPick={onPick}
        />
      </DialogContent>
    </Dialog>
  );
}
