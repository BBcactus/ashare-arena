import { MobileDataCards } from "@/components/market/mobile-data-cards";
import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Activity, ChevronLeft, ChevronRight } from "lucide-react"
import { useEffect, useState } from "react"
import { useNavigate, useSearchParams } from "react-router-dom"

import { AuctionProcessSheet } from "@/components/market/auction-process-sheet";
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import { Input } from "@/components/ui/input"
import { Pagination } from "@/components/ui/pagination"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { changeClass, formatAmount, formatPrice, formatRatioPct, toneClass } from "@/lib/format"
import { paginationView } from "@/lib/pagination-model"
import { useAuctionBoard } from "@/lib/queries"

type Order = "amount" | "pct" | "desc"
type Filter = "all" | "limit" | "up3" | "down3"

const BUCKETS = [
  { key: "up5", label: "高开 >5%", tone: "up" },
  { key: "up3", label: "高开 3-5%", tone: "up" },
  { key: "up0", label: "微高 0-3%", tone: "up" },
  { key: "flat", label: "平开", tone: "flat" },
  { key: "down0", label: "微低 0-3%", tone: "down" },
  { key: "down3", label: "低开 3-5%", tone: "down" },
  { key: "down5", label: "低开 >5%", tone: "down" },
] as const

type BucketKey = (typeof BUCKETS)[number]["key"]

/** 集合竞价：强弱分布 + 竞价明细（服务端排序/筛选/搜索 + 统一分页）。 */
export function AuctionPage() {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const initialOrder = params.get("order")
  const initialFilter = params.get("filter")
  const [order, setOrder] = useState<Order>(
    initialOrder === "pct" || initialOrder === "desc" ? initialOrder : "amount"
  )
  const [filter, setFilter] = useState<Filter>(
    initialFilter === "limit" || initialFilter === "up3" || initialFilter === "down3"
      ? initialFilter
      : "all"
  )
  const [search, setSearch] = useState(params.get("q") ?? "")
  const [keyword, setKeyword] = useState(params.get("q") ?? "")
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(100)
  const [processCode, setProcessCode] = useState<string | null>(null)

  // 排序/筛选/搜索写回 URL，刷新与分享不丢
  useEffect(() => {
    const merged = new URLSearchParams(params)
    merged.set("order", order)
    merged.set("filter", filter)
    if (keyword) merged.set("q", keyword)
    else merged.delete("q")
    if (merged.toString() !== params.toString()) {
      setParams(merged, { replace: true })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [order, filter, keyword])

  // 输入防抖：300ms 后才发请求，避免每敲一个字打一次库
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setKeyword(search.trim())
      setPage(1)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [search])

  const dataQuery = useAuctionBoard(page, pageSize, order, filter, keyword);
  const { data, isLoading } = dataQuery
  if (dataQuery.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="集合竞价" />
        <ErrorState
          message={dataQuery.error?.message}
          onRetry={() => void dataQuery.refetch()}
        />
      </div>
    );
  const fact = data?.fact
  const summary = fact?.summary
  const rows = (fact?.items ?? []).map((row, index) => ({
    ...row,
    rank: ((fact?.pagination?.page ?? 1) - 1) * (fact?.pagination?.page_size ?? pageSize) + index + 1,
    pct: row.change_pct == null ? null : Number(row.change_pct),
  }))
  const selectStock = (code: string) => navigate("/market/stock/" + code)
  const counts = (summary?.counts ?? {}) as Partial<Record<BucketKey, number>>
  const pageView = paginationView(fact?.pagination)
  const showMobilePager = !!pageView && pageView.totalPages > 1

  return (
    <div className="space-y-4">
      <PageHeader title="集合竞价" back={{ to: "/market" }} />
      <MarketNav />
      <Card>
        <CardHeaderRow>
          <div className="space-y-1">
            <CardTitle className="flex items-center gap-2">
              集合竞价
              <Badge variant={summary?.is_snapshot ? "default" : "secondary"}>
                {summary?.is_snapshot ? "09:25 快照" : "日线还原"}
              </Badge>
            </CardTitle>
            <CardDescription>
              {fact?.trade_date ?? "无数据"} · 09:25 撮合快照
            </CardDescription>
          </div>

        </CardHeaderRow>
      </Card>

      {isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : (
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">竞价强弱</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
              {BUCKETS.map((bucket) => {
                const tone = toneClass(bucket.tone) || "text-foreground"
                return (
                  <div key={bucket.key} className="rounded-md border p-2">
                    <div className="text-[11px] text-muted-foreground">{bucket.label}</div>
                    <div className={`tabular-nums text-lg font-semibold ${tone}`}>{counts[bucket.key] ?? 0}</div>
                  </div>
                )
              })}
            </div>
            <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
              <div>
                <div className="text-muted-foreground">平均竞价涨跌</div>
                <div className={`tabular-nums ${changeClass(summary?.avg_pct ?? null)}`}>
                  {summary ? formatRatioPct(String(summary.avg_pct ?? 0), 2) : "—"}
                </div>
              </div>
              <div>
                <div className="text-muted-foreground">竞价总额</div>
                <div className="tabular-nums">{summary ? formatAmount(summary.amount) : "—"}</div>
              </div>
              <div>
                <div className="text-muted-foreground">覆盖只数</div>
                <div className="tabular-nums">{summary?.count ?? "—"}</div>
              </div>
              <div>
                <div className="text-muted-foreground">高开占比</div>
                <div className="tabular-nums">{summary ? formatRatioPct(summary.up_ratio, 1) : "—"}</div>
              </div>
            </div>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <CardTitle className="text-sm">
              竞价明细{fact?.pagination ? ` · ${fact.pagination.total} 只` : ""}
            </CardTitle>
            <div className="flex flex-wrap items-center gap-2">
              <Input
                className="h-8 w-40"
                placeholder="代码 / 名称 / 拼音首字母，如 yhdz"
                value={search}
                onChange={(event) => setSearch(event.currentTarget.value)}
              />
              {(
                [
                  ["amount", "竞价额"],
                  ["pct", "高开"],
                  ["desc", "低开"],
                ] as const
              ).map(([key, label]) => (
                <Button
                  key={key}
                  size="sm"
                  variant={order === key ? "default" : "outline"}
                  onClick={() => {
                    setOrder(key)
                    setPage(1)
                  }}
                >
                  {label}
                </Button>
              ))}
              {(
                [
                  ["all", "全部"],
                  ["limit", "竞价涨停"],
                  ["up3", "高开>3%"],
                  ["down3", "低开>3%"],
                ] as const
              ).map(([key, label]) => (
                <Button
                  key={key}
                  size="sm"
                  variant={filter === key ? "secondary" : "ghost"}
                  onClick={() => {
                    setFilter(key)
                    setPage(1)
                  }}
                >
                  {label}
                </Button>
              ))}
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {isLoading ? (
            <TableSkeleton rows={8} />
          ) : rows.length === 0 ? (
            <EmptyState message="暂无竞价数据" />
          ) : (
            <>
              <MobileDataCards
                onSelect={selectStock}
                rows={rows.map((row) => ({
                  code: row.code,
                  title: <>{row.name ?? row.code}{row.is_limit && <Badge>竞价涨停</Badge>}</>,
                  fields: [
                    { label: "排名", value: row.rank, className: "text-muted-foreground" },
                    { label: "竞价涨跌", value: formatRatioPct(row.change_pct, 2), className: changeClass(row.pct) },
                    { label: "竞价价", value: formatPrice(row.auction_price) },
                    { label: "竞价额", value: formatAmount(row.auction_amount) },
                    { label: "占昨额%", value: formatRatioPct(row.match_ratio, 1, false), className: "text-muted-foreground" },
                    { label: "涨停价", value: formatPrice(row.limit_up), className: "text-muted-foreground" },
                  ],
                  actions: (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={(event) => {
                        event.stopPropagation()
                        setProcessCode(row.code)
                      }}
                    >
                      <Activity />
                      竞价过程
                    </Button>
                  ),
                }))}
              />
              <div className="hidden overflow-x-auto sm:block">
                <Table className="min-w-[780px]">
                  <TableHeader>
                    <TableRow>
                      <TableHead className="w-14">#</TableHead>
                      <TableHead>股票</TableHead>
                      <TableHead className="text-right tabular-nums">竞价涨跌</TableHead>
                      <TableHead className="text-right tabular-nums">竞价价</TableHead>
                      <TableHead className="text-right tabular-nums">竞价额</TableHead>
                      <TableHead className="text-right tabular-nums">占昨额%</TableHead>
                      <TableHead className="text-right tabular-nums">涨停价</TableHead>
                      <TableHead className="text-right">过程</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {rows.map((row) => {
                      const { rank, pct } = row
                      return (
                        <TableRow
                          key={row.code}
                          className="cursor-pointer"
                          onClick={() => selectStock(row.code)}
                        >
                          <TableCell className="tabular-nums text-muted-foreground">{rank}</TableCell>
                          <TableCell>
                            <div className="flex items-center gap-1.5">
                              <span>{row.name ?? row.code}</span>
                              {row.is_limit && <Badge>竞价涨停</Badge>}
                            </div>
                            <div className="tabular-nums text-[11px] text-muted-foreground">{row.code}</div>
                          </TableCell>
                          <TableCell className={`tabular-nums text-right ${changeClass(pct)}`}>
                            {formatRatioPct(row.change_pct, 2)}
                          </TableCell>
                          <TableCell className="tabular-nums text-right">{formatPrice(row.auction_price)}</TableCell>
                          <TableCell className="tabular-nums text-right">{formatAmount(row.auction_amount)}</TableCell>
                          <TableCell className="tabular-nums text-right text-muted-foreground">
                            {formatRatioPct(row.match_ratio, 1, false)}
                          </TableCell>
                          <TableCell className="tabular-nums text-right text-muted-foreground">
                            {formatPrice(row.limit_up)}
                          </TableCell>
                          <TableCell className="text-right">
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-7 px-2"
                              onClick={(event) => {
                                event.stopPropagation()
                                setProcessCode(row.code)
                              }}
                            >
                              <Activity className="size-3.5" />
                              过程
                            </Button>
                          </TableCell>
                        </TableRow>
                      )
                    })}
                  </TableBody>
                </Table>
              </div>
            </>
          )}
          <Pagination
            className="mt-2 max-sm:hidden"
            pagination={fact?.pagination}
            onChange={setPage}
            onPageSizeChange={(size) => {
              setPageSize(size)
              setPage(1)
            }}
            unit="只"
          />
          {showMobilePager && (
            <div aria-hidden className="h-16 sm:hidden" />
          )}
        </CardContent>

        {pageView && showMobilePager ? (
          <nav
            aria-label="竞价明细分页"
            className="fixed inset-x-0 bottom-[var(--app-tabbar-h)] z-30 flex items-center justify-between gap-2 border-t bg-background/95 px-3 py-2 backdrop-blur sm:hidden"
          >
            <span className="text-[11px] tabular-nums text-muted-foreground">
              第 <b className="text-foreground">{pageView.page}</b>/
              {pageView.totalPages} 页 · {pageView.total} 只
            </span>
            <div className="flex items-center gap-1">
              <Button
                size="sm"
                variant="outline"
                className="h-8 px-2"
                aria-label="上一页"
                disabled={!pageView.canPrevious}
                onClick={() => setPage(pageView.page - 1)}
              >
                <ChevronLeft />
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="h-8 px-2"
                aria-label="下一页"
                disabled={!pageView.canNext}
                onClick={() => setPage(pageView.page + 1)}
              >
                <ChevronRight />
              </Button>
              {[20, 50, 100].map((size) => (
                <Button
                  key={size}
                  size="sm"
                  variant={pageView.pageSize === size ? "secondary" : "ghost"}
                  className="h-8 px-2 text-[11px]"
                  aria-label={`每页 ${size} 条`}
                  aria-pressed={pageView.pageSize === size}
                  onClick={() => {
                    setPageSize(size)
                    setPage(1)
                  }}
                >
                  {size}
                </Button>
              ))}
            </div>
          </nav>
        ) : null}
      </Card>

      <AuctionProcessSheet
        code={processCode}
        tradeDate={fact?.trade_date ?? null}
        onOpenChange={(open) => {
          if (!open) setProcessCode(null)
        }}
      />
    </div>
  )
}
