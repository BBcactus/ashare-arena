import { useState } from "react";

import { AgentConnectCard } from "@/components/agents/agent-connect-card";
import { MyAgentsCard } from "@/components/agents/my-agents-card";
import { AccountSummary } from "@/components/portfolio/account-summary";
import { OrderPanel } from "@/components/portfolio/order-panel";
import { OrdersTable } from "@/components/portfolio/orders-table";
import { PositionsTable } from "@/components/portfolio/positions-table";
import { TradesTable } from "@/components/portfolio/trades-table";
import { Card, CardContent } from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { formatPrice } from "@/lib/format";
import {
  useAccount,
  useOrders,
  usePositions,
  useTrades,
} from "@/lib/trading-queries";
import type { PositionItem } from "@/lib/types";

export function MePage() {
  const account = useAccount();
  const positions = usePositions();
  const orders = useOrders();
  const trades = useTrades();
  const [preset, setPreset] = useState<{
    code: string;
    price: string;
    qty: number;
  } | null>(null);

  const handleSell = (position: PositionItem) => {
    setPreset({
      code: position.code,
      price: formatPrice(position.last_price),
      qty: position.sellable_qty,
    });
  };

  return (
    <div className="space-y-4">
      <MyAgentsCard />

      <AgentConnectCard />

      <AccountSummary
        account={account.data?.fact}
        loading={account.isLoading}
        error={account.error ? (account.error as Error).message : null}
        gap={account.data?.gap ?? null}
      />

      <OrderPanel preset={preset} />

      <Card>
        <CardContent className="p-3 sm:p-4">
          <Tabs defaultValue="positions">
            <TabsList className="grid w-full grid-cols-3">
              <TabsTrigger value="positions">持仓</TabsTrigger>
              <TabsTrigger value="orders">委托</TabsTrigger>
              <TabsTrigger value="trades">成交</TabsTrigger>
            </TabsList>

            <TabsContent value="positions" className="mt-4">
              <PositionsTable
                positions={positions.data?.fact ?? []}
                onSell={handleSell}
              />
            </TabsContent>
            <TabsContent value="orders" className="mt-4">
              <OrdersTable orders={orders.data?.fact ?? []} />
            </TabsContent>
            <TabsContent value="trades" className="mt-4">
              <TradesTable trades={trades.data?.fact ?? []} />
            </TabsContent>
          </Tabs>
        </CardContent>
      </Card>
    </div>
  );
}
