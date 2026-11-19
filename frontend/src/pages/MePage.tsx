import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

export function MePage() {
  return (
    <Card>
      <CardHeader>
        <CardTitle>我的</CardTitle>
        <CardDescription>开发中</CardDescription>
      </CardHeader>
      <CardContent className="text-sm text-muted-foreground">
        账户概览与持仓、日历、任务、下单、Agent 管理等入口将在后续切片接入。
      </CardContent>
    </Card>
  );
}
