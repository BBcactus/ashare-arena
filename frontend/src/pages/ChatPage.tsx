import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

export function ChatPage() {
  return (
    <Card>
      <CardHeader>
        <CardTitle>对话</CardTitle>
        <CardDescription>开发中</CardDescription>
      </CardHeader>
      <CardContent className="text-sm text-muted-foreground">
        与 agent 的对话窗口将在后续切片接入，包括消息流、快捷指令与输入栏。
      </CardContent>
    </Card>
  );
}
