import { Navigate, useLocation } from "react-router-dom";

import { findAdminNav } from "@/components/admin/admin-nav";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

export function AdminPlaceholderPage() {
  const location = useLocation();
  const item = findAdminNav(location.pathname);

  if (!item) return <Navigate to="/admin" replace />;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <h1 className="text-2xl font-semibold tracking-tight">{item.label}</h1>
        <Badge variant="secondary">切片 {item.slice}</Badge>
        <Badge variant="outline">待建设</Badge>
      </div>
      <p className="text-sm text-muted-foreground">{item.description}</p>

      <Card>
        <CardHeader>
          <CardTitle>计划能力</CardTitle>
          <CardDescription>
            该模块排在切片 {item.slice}；接口与页面会同步交付，验收后再进入下一片。
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ul className="list-inside list-disc space-y-1 text-sm text-muted-foreground">
            {item.plans.map((plan) => (
              <li key={plan}>{plan}</li>
            ))}
          </ul>
        </CardContent>
      </Card>
    </div>
  );
}
