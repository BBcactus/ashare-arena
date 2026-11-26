import { PageHeader } from "@/components/layout/page-header";
import { ShieldAlert } from "lucide-react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader } from "@/components/ui/card";

export function AdminForbiddenPage() {
  return (
    <div className="space-y-4 flex min-h-[60vh] items-center justify-center">
      <Card className="w-full max-w-md">
        <CardHeader variant="description">
          <ShieldAlert className="mb-2 h-6 w-6 text-destructive" />
          <PageHeader title="没有访问权限" />
          <CardDescription>
            当前管理员缺少该模块的权限点，或账号已被停用。
          </CardDescription>
        </CardHeader>
        <CardContent className="flex gap-2">
          <Button asChild>
            <Link to="/admin">返回总览</Link>
          </Button>
          <Button variant="outline" asChild>
            <Link to="/chat">返回交易台</Link>
          </Button>
        </CardContent>
      </Card>
    </div>
  );
}
