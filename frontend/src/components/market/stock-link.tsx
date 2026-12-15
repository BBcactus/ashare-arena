import { ArrowUpRight } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { useQuote } from "@/lib/queries";
import { cn } from "@/lib/utils";

/**
 * 个股详情入口（I03）。
 *
 * 选股结果 / 盘中突破只把可读的股票名做成链接，不接管整行：行内还有「命中原因」
 * 这类展开按钮，整行点击会让两个热区抢同一次点击。入口用独立焦点环，键盘 Tab
 * 与触摸都能到达；读屏名称带上代码，避免同名股票分不清。
 *
 * 不传 children 时保持旧版「代码 + 名称」写法（账户/委托/成交表在用），
 * 名称缺失时才回源查一次行情。
 */
export function StockLink({
  code,
  name,
  children,
  className,
}: {
  code: string;
  name?: string | null;
  children?: ReactNode;
  className?: string;
}) {
  if (children !== undefined) {
    return (
      <Link
        to={`/market/stock/${code}`}
        aria-label={name ? `查看 ${name}（${code}）个股详情` : `查看 ${code} 个股详情`}
        className={cn(
          "-mx-1 inline-flex min-w-0 max-w-full items-center gap-1 rounded-sm px-1 py-0.5 font-medium hover:text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
          className,
        )}
      >
        {children}
        <ArrowUpRight aria-hidden className="size-3 shrink-0 text-muted-foreground" />
      </Link>
    );
  }
  return <QuotedStockLink code={code} name={name} className={className} />;
}

/** 旧版「代码 + 名称」写法：名称没传时按代码补一次行情，别让链接只有一串数字。 */
function QuotedStockLink({
  code,
  name,
  className,
}: {
  code: string;
  name?: string | null;
  className?: string;
}) {
  const quote = useQuote(name ? null : code);
  const label = name ?? quote.data?.fact?.name;
  return (
    <Link
      to={`/market/stock/${code}`}
      aria-label={label ? `查看 ${label}（${code}）个股详情` : undefined}
      className={cn("font-medium hover:underline", className)}
    >
      {code}
      <span>{label}</span>
    </Link>
  );
}
