import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

export function ArenaPage() {
  return (
    <Card>
      <CardHeader>
        <CardTitle>大赛</CardTitle>
        <CardDescription>开发中</CardDescription>
      </CardHeader>
      <CardContent className="text-sm text-muted-foreground">
        排行榜、赛制说明与战绩档案将在后续切片接入。
      </CardContent>
    </Card>
  );
}
