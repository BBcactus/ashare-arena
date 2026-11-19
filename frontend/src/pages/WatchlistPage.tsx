import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

export function WatchlistPage() {
  return (
    <Card>
      <CardHeader>
        <CardTitle>自选</CardTitle>
        <CardDescription>开发中</CardDescription>
      </CardHeader>
      <CardContent className="text-sm text-muted-foreground">
        自选分组、自选股行情摘要与自选管理将在后续切片接入。
      </CardContent>
    </Card>
  );
}
