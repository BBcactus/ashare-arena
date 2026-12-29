/**
 * 「竞价过程」抽屉：单票 09:15–09:25 的逐帧虚拟匹配。
 *
 * 数据来自 `useAuctionProcess`（`GET /market/auction/process`）；内容三态
 * （加载 / 无帧空态 + gap / 有帧 + 缺帧黄条）都在 `AuctionProcessView`。
 */

import { AuctionProcessView } from "@/components/market/auction-process-view";
import { Badge } from "@/components/ui/badge";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { cn } from "@/lib/utils";
import { useAuctionProcess } from "@/lib/queries";

export interface AuctionProcessSheetProps {
  code: string | null;
  tradeDate?: string | null;
  onOpenChange: (open: boolean) => void;
}

export function AuctionProcessSheet({ code, tradeDate, onOpenChange }: AuctionProcessSheetProps) {
  const query = useAuctionProcess(code, tradeDate);
  const fact = query.data?.fact ?? null;
  const missingFrames = fact ? fact.frame_count < fact.expected_frames : false;

  return (
    <Sheet open={Boolean(code)} onOpenChange={onOpenChange}>
      <SheetContent className="w-full overflow-y-auto p-4 sm:max-w-2xl sm:p-6">
        <SheetHeader className="pr-8">
          <SheetTitle className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-base">
            <span className="truncate">{fact?.name ?? code ?? "竞价过程"}</span>
            {fact?.code || code ? (
              <span className="font-mono text-xs font-normal text-muted-foreground">
                {fact?.code ?? code}
              </span>
            ) : null}
          </SheetTitle>
          <SheetDescription className="flex flex-wrap items-center gap-2 text-xs">
            <span>竞价过程</span>
            {fact ? <span>{fact.trade_date}</span> : null}
            {fact ? (
              <span className={cn("tabular-nums", missingFrames && "text-amber-600 dark:text-amber-400")}>
                {fact.frame_count}/{fact.expected_frames} 帧
              </span>
            ) : null}
            {fact?.summary.touched_limit_up ? (
              <Badge variant="destructive" className="h-5 px-1.5 text-[10px]">
                触及涨停
              </Badge>
            ) : null}
          </SheetDescription>
        </SheetHeader>

        <div className="mt-4">
          <AuctionProcessView
            fact={fact}
            gap={query.data?.gap}
            isLoading={query.isLoading}
            isError={query.isError}
            errorMessage={query.error?.message}
            onRetry={() => void query.refetch()}
          />
        </div>
      </SheetContent>
    </Sheet>
  );
}
