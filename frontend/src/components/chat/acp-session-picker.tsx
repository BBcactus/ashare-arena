import type { AgentId } from "@/lib/identity-ids";
import { useAcpSessions } from "@/lib/agent-queries";
import { formatSessionTokens } from "@/lib/chat-commands";
import { formatBeijingTime } from "@/lib/time";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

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
  const items = sessions.data?.items ?? [];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>历史会话</DialogTitle>
          <DialogDescription>
            切回后下一轮从那段会话的上下文继续
          </DialogDescription>
        </DialogHeader>
        {sessions.isPending ? (
          <p className="py-6 text-sm text-muted-foreground">读取中…</p>
        ) : sessions.isError ? (
          <p className="py-6 text-sm text-destructive">
            {(sessions.error as Error).message}
          </p>
        ) : items.length === 0 ? (
          <p className="py-6 text-sm text-muted-foreground">
            {sessions.data?.supported === false
              ? sessions.data.message || "当前执行端不支持会话复用"
              : "还没有可恢复的会话。一段会话跑满一轮后才会进历史。"}
          </p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-36">时间</TableHead>
                <TableHead className="w-16 text-right tabular-nums">轮数</TableHead>
                <TableHead className="w-20 text-right tabular-nums">累计</TableHead>
                <TableHead>首条消息</TableHead>
                <TableHead className="w-20" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((item) => (
                <TableRow key={item.session_id}>
                  <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                    {formatBeijingTime(item.ended_at, {
                      date: true,
                      fallback: "—",
                    })}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {item.turns}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {formatSessionTokens(item.total_tokens)}
                  </TableCell>
                  <TableCell className="max-w-[22rem]">
                    <span className={item.summary ? "" : "text-muted-foreground"}>
                      {item.summary || "（没有记录首条消息）"}
                    </span>
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {item.current ? (
                      <Badge variant="secondary">当前</Badge>
                    ) : (
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={picking}
                        onClick={() => onPick(item.session_id)}
                      >
                        切回
                      </Button>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </DialogContent>
    </Dialog>
  );
}
