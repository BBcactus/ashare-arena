import { useMemo, useState } from "react"
import { Link, useNavigate } from "react-router-dom"
import { ArrowLeft } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { changeClass, formatAmount, formatPercent, formatPrice, formatRatioPct } from "@/lib/format"
import { useAuctionBoard } from "@/lib/queries"
import type { AuctionRow } from "@/lib/types"

type Order = "amount" | "pct" | "desc"
type Filter = "all" | "limit" | "up3" | "down3"

const PAGE_SIZE = 100

const BUCKETS = [
  { key: "up5", label: "高开 >5%", tone: "up" },
  { key: "up3", label: "高开 3-5%", tone: "up" },
  { key: "up0", label: "微高 0-3%", tone: "up" },
  { key: "flat", label: "平开", tone: "flat" },
  { key: "down0", label: "微低 0-3%", tone: "down" },
  { key: "down3", label: "低开 3-5%", tone: "down" },
  { key: "down5", label: "低开 >5%", tone: "down" },
] as const

function num(value: string | null): number {
  return value == null ? Number.NaN : Number(value)
}

/** 集合竞价：强弱分布 + 竞价榜（09:25 快照，盘后读本地库）。 */
export function AuctionPage() {
  const navigate = useNavigate()
  const { data, isLoading } = useAuctionBoard(800)
  const [order, setOrder] = useState<Order>("amount")
  const [filter, setFilter] = useState<Filter>("all")
  const [search, setSearch] = useState("")
  const [page, setPage] = useState(0)

  const fact = data?.fact
  const summary = fact?.summary
  const rows = fact?.rows ?? []

  const sorted = useMemo(() => {
    const keyword = search.trim().toLowerCase()
    const filtered = rows.filter((row) => {
      if (keyword) {
        const hit =
          row.code.toLowerCase().includes(keyword) ||
          (row.name ?? "").toLowerCase().includes(keyword)
        if (!hit) return false
      }
      const pct = num(row.change_pct) * 100
      if (filter === "limit") return row.is_limit
      if (filter === "up3") return pct > 3
      if (filter === "down3") return pct < -3
      return true
    })
    const pick = (row: AuctionRow) => {
      if (order === "pct") return num(row.change_pct)
      if (order === "desc") return -num(row.change_pct)
      return num(row.auction_amount)
    }
    return [...filtered].sort((a, b) => {
      const left = pick(a)
      const right = pick(b)
      if (Number.isNaN(left)) return 1
      if (Number.isNaN(right)) return -1
      return right - left
    })
  }, [rows, order, filter, search])

  const totalPages = Math.max(1, Math.ceil(sorted.length / PAGE_SIZE))
  const safePage = Math.min(page, totalPages - 1)
  const pageRows = sorted.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE)

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row items-start justify-between space-y-0">
          <div className="space-y-1">
            <CardTitle className="flex items-center gap-2">
              集合竞价
              <Badge variant={summary?.is_snapshot ? "default" : "secondary"}>
                {summary?.is_snapshot ? "09:25 快照" : "日线还原"}
              </Badge>
            </CardTitle>
            <CardDescription>
              {fact?.trade_date ?? "无数据"} · 09:25 撮合快照 · 「占昨额」= 竞价额 / 昨日成交额
            </CardDescription>
          </div>
          <Button variant="outline" size="sm" asChild>
            <Link to="/market">
              <ArrowLeft /> 返回行情
            </Link>
          </Button>
        </CardHeader>
      </Card>

      {isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : (
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm">竞价强弱</CardTitle>
            <CardDescription>
              全市场口径 · {summary?.is_snapshot ? "竞价额 = 09:25 撮合额" : "这天没快照，只有涨跌幅"}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
              {BUCKETS.map((bucket) => {
                const value = summary?.counts?.[bucket.key] ?? 0
                const tone =
                  bucket.tone === "up" ? "text-up" : bucket.tone === "down" ? "text-down" : "text-foreground"
                return (
                  <div key={bucket.key} className="rounded-md border p-2">
                    <div className="text-[11px] text-muted-foreground">{bucket.label}</div>
                    <div className={`num text-lg font-semibold ${tone}`}>{value}</div>
                  </div>
                )
              })}
            </div>
            <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
              <div>
                <div className="text-muted-foreground">平均竞价涨跌</div>
                <div className={`num ${changeClass(summary?.avg_pct ?? null)}`}>
                  {summary ? formatRatioPct(String(summary.avg_pct ?? 0), 2) : "—"}
                </div>
              </div>
              <div>
                <div className="text-muted-foreground">竞价总额</div>
                <div className="num">{summary ? formatAmount(summary.amount) : "—"}</div>
              </div>
              <div>
                <div className="text-muted-foreground">覆盖只数</div>
                <div className="num">{summary?.count ?? "—"}</div>
              </div>
              <div>
                <div className="text-muted-foreground">高开占比</div>
                <div className="num">
                  {summary ? formatPercent(summary.up_ratio * 100, 1) : "—"}
                </div>
              </div>
            </div>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader className="gap-2 pb-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <CardTitle className="text-sm">
              竞价明细{sorted.length ? ` · ${sorted.length} 只` : ""}
            </CardTitle>
            <div className="flex flex-wrap items-center gap-2">
              <Input
                className="h-8 w-40"
                placeholder="搜索代码或名称"
                value={search}
                onChange={(event) => {
                  setSearch(event.currentTarget.value)
                  setPage(0)
                }}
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
                  onClick={() => setOrder(key)}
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
                    setPage(0)
                  }}
                >
                  {label}
                </Button>
              ))}
            </div>
          </div>
        </CardHeader>
        <CardContent className="pt-0">
          {isLoading ? (
            <Skeleton className="h-64 w-full" />
          ) : sorted.length === 0 ? (
            <div className="py-8 text-center text-xs text-muted-foreground">
              这一天没有竞价数据（非交易日，或者 09:25 还没抓）
            </div>
          ) : (
            <div className="overflow-x-auto">
              <Table className="min-w-[720px]">
                <TableHeader>
                  <TableRow>
                    <TableHead className="w-12">#</TableHead>
                    <TableHead>股票</TableHead>
                    <TableHead className="text-right">竞价涨跌</TableHead>
                    <TableHead className="text-right">竞价价</TableHead>
                    <TableHead className="text-right">竞价额</TableHead>
                    <TableHead className="text-right">占昨额</TableHead>
                    <TableHead className="text-right">涨停价</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {pageRows.map((row, index) => (
                    <TableRow
                      key={row.code}
                      className="cursor-pointer"
                      onClick={() => navigate(`/market/stock/${row.code}`)}
                    >
                      <TableCell className="num text-muted-foreground">
                        {safePage * PAGE_SIZE + index + 1}
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-1.5">
                          <span>{row.name ?? row.code}</span>
                          {row.is_limit && <Badge>竞价涨停</Badge>}
                        </div>
                        <div className="num text-[11px] text-muted-foreground">{row.code}</div>
                      </TableCell>
                      <TableCell className={`num text-right ${changeClass(num(row.change_pct))}`}>
                        {formatRatioPct(row.change_pct, 2)}
                      </TableCell>
                      <TableCell className="num text-right">{formatPrice(row.auction_price)}</TableCell>
                      <TableCell className="num text-right">{formatAmount(row.auction_amount)}</TableCell>
                      <TableCell className="num text-right text-muted-foreground">
                        {row.match_ratio ? `${(Number(row.match_ratio) * 100).toFixed(1)}%` : "—"}
                      </TableCell>
                      <TableCell className="num text-right text-muted-foreground">
                        {formatPrice(row.limit_up)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
          {totalPages > 1 && (
            <div className="mt-2 flex items-center justify-between border-t pt-2 text-[11px] text-muted-foreground">
              <span>
                第 <b className="num text-foreground">{safePage + 1}</b> / {totalPages} 页 · 共{" "}
                {sorted.length} 只
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  size="sm"
                  variant="outline"
                  disabled={safePage === 0}
                  onClick={() => setPage(safePage - 1)}
                >
                  上一页
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={safePage >= totalPages - 1}
                  onClick={() => setPage(safePage + 1)}
                >
                  下一页
                </Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
