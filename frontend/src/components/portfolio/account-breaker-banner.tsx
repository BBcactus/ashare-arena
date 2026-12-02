import { TriangleAlert } from "lucide-react";
import { toast } from "sonner";

import { ErrorState } from "@/components/market/data-state";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api-error";
import { useClearAccountBreaker } from "@/lib/account-queries";
import type { AccountBreaker } from "@/lib/account-types";
import type { AccountId } from "@/lib/identity-ids";

function negativeRatio(value: string | number | null | undefined): string {
  const ratio = Number(value);
  if (!Number.isFinite(ratio)) return "—";
  return `-${Math.abs(ratio * 100).toFixed(2)}%`;
}

function ratio(value: string | number | null | undefined): string {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "—";
  return `${Math.abs(parsed * 100).toFixed(2)}%`;
}

export function breakerClearErrorMessage(error: unknown): string {
  if (
    error instanceof ApiError &&
    error.status === 409 &&
    error.code === "risk.breaker.not_active"
  ) {
    return "该账户当日没有生效中的日亏损熔断，可能已被解除，请刷新后重试。";
  }
  return error instanceof Error ? error.message : "解除熔断失败，请稍后重试。";
}

export function AccountBreakerBanner({
  accountId,
  accountName,
  breaker,
}: {
  accountId: AccountId;
  accountName?: string | null;
  breaker?: AccountBreaker | null;
}) {
  const clear = useClearAccountBreaker(accountId);
  if (!breaker || breaker.status !== "active") return null;

  const name = accountName?.trim();
  const errorText = clear.error ? breakerClearErrorMessage(clear.error) : null;
  const clearBreaker = async () => {
    try {
      await clear.mutateAsync();
      toast.success(name ? `账户「${name}」的日亏损熔断已解除` : "日亏损熔断已解除");
    } catch (error) {
      toast.error(breakerClearErrorMessage(error));
    }
  };

  return (
    <Alert variant="destructive">
      <TriangleAlert className="size-4" />
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <AlertTitle>
            {name ? `账户「${name}」已触发日亏损熔断` : "已触发日亏损熔断"}
          </AlertTitle>
          <AlertDescription className="space-y-1">
            <p className="tabular-nums">
              当日亏损 {negativeRatio(breaker.loss_pct)}，阈值 {ratio(breaker.limit_pct)}。
            </p>
            <p>
              当前只能平仓；解除后当日可继续开仓，但仍需满足账户日亏损规则。
            </p>
          </AlertDescription>
        </div>
        <Button
          type="button"
          size="sm"
          variant="destructive"
          className="shrink-0"
          disabled={clear.isPending}
          onClick={() => void clearBreaker()}
        >
          {clear.isPending ? "解除中…" : "解除"}
        </Button>
      </div>
      {errorText ? (
        <div className="mt-3">
          <ErrorState inline message={errorText} onRetry={() => void clearBreaker()} />
        </div>
      ) : null}
    </Alert>
  );
}
