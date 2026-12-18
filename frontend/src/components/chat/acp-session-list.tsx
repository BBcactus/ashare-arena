import type { AcpSessionListResult } from "@/lib/agent-types";
import { formatSessionTokens, readAcpSessionList } from "@/lib/chat-commands";
import { formatBeijingTime } from "@/lib/time";
import type { ToolResult } from "@/lib/types";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

/**
 * `/resume` 列表的渲染体：把查询态（加载 / 网络错 / 工具信封 fact 与 gap）显式分开。
 *
 * 服务端成功返回的是 `{fact, gap, evidence, as_of}`：`fact.items` 才是会话行；
 * `gap` / 缺 fact 用错误态展示，不能伪装成「还没有可恢复的会话」。
 */
export function AcpSessionListBody({
  data,
  loading,
  error,
  picking = false,
  onPick,
}: {
  data: ToolResult<AcpSessionListResult> | null | undefined;
  loading: boolean;
  error: Error | null;
  picking?: boolean;
  onPick: (sessionId: string) => void;
}) {
  if (loading) {
    return <p className="py-6 text-sm text-muted-foreground">读取中…</p>;
  }
  if (error) {
    return (
      <p className="py-6 text-sm text-destructive">{error.message}</p>
    );
  }
  const resolved = readAcpSessionList(data);
  if (resolved.error || !resolved.fact) {
    return (
      <p className="py-6 text-sm text-destructive">
        {resolved.error ?? "服务端没有返回会话列表"}
      </p>
    );
  }
  const fact = resolved.fact;
  const items = fact.items ?? [];
  if (items.length === 0) {
    return (
      <p className="py-6 text-sm text-muted-foreground">
        {fact.supported === false
          ? fact.message || "当前执行端不支持会话复用"
          : "还没有可恢复的会话。一段会话跑满一轮后才会进历史。"}
      </p>
    );
  }
  return (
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
  );
}
