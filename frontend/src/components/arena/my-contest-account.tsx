import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { formatAmount } from "@/lib/format";
import type { MyAccount } from "@/lib/account-types";

export function MyContestAccount({ account }: { account: MyAccount | null }) {
  return <Card>
    <CardHeader><CardTitle className="text-base">我的比赛账户</CardTitle></CardHeader>
    <CardContent>
      {account ? <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
        <div><div className="text-xs text-muted-foreground">账户名称</div><div className="font-medium">{account.name}</div></div>
        <div><div className="text-xs text-muted-foreground">初始资金</div><div className="font-medium tabular-nums">¥{formatAmount(account.initial_capital)}</div></div>
        <div><div className="text-xs text-muted-foreground">当前资金</div><div className="font-medium tabular-nums">¥{formatAmount(account.equity ?? account.cash)}</div></div>
        <div><div className="text-xs text-muted-foreground">状态</div><Badge variant="secondary">{account.contest_phase === "finished" || account.contest_phase === "archived" ? "已结束·待归档" : account.contest_phase === "applying" ? "报名中" : "比赛中"}</Badge></div>
      </div> : <p className="text-sm text-muted-foreground">尚未分配比赛账户</p>}
    </CardContent>
  </Card>;
}
