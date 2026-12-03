import { SearchInput } from "@/components/ui/search-input";
import { Button } from "@/components/ui/button";
import { useSearchParams } from "react-router-dom";
import { Trophy } from "lucide-react";
import { PageHeader } from "@/components/layout/page-header";
import { ContestListCard } from "@/components/arena/contest-list-card";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useContests } from "@/lib/competition-queries";
import {
  CONTEST_FILTERS,
  CONTEST_DURATIONS,
  matchesContestSearch,
  matchesContestFilter,
  type ContestFilter,
} from "@/lib/arena-view";
export function ArenaPage() {
  const [params, setParams] = useSearchParams();
  const raw = params.get("status") ?? "all";
  const filter: ContestFilter = CONTEST_FILTERS.some(
    (item) => item.value === raw,
  )
    ? (raw as ContestFilter)
    : "all";
  const query = params.get("q") ?? "";
  const rawDuration = params.get("duration") ?? "all";
  const duration = CONTEST_DURATIONS.some((item) => item.value === rawDuration)
    ? rawDuration
    : "all";
  const patch = (key: string, value: string) => {
    const next = new URLSearchParams(params);
    if (!value || value === "all") next.delete(key);
    else next.set(key, value);
    setParams(next, { replace: true });
  };
  const contests = useContests();
  const list = (contests.data?.items ?? []).filter(
    (contest) =>
      matchesContestFilter(contest.status, filter) &&
      matchesContestSearch(contest, query, duration),
  );
  return (
    <div className="space-y-4">
      <PageHeader
        title={
          <span className="inline-flex items-center gap-2">
            <Trophy className="size-5 text-primary" />
            大赛
          </span>
        }
      />
      <Tabs value={filter} onValueChange={(value) => patch("status", value)}>
        <TabsList className="flex h-auto w-full flex-wrap justify-start gap-1">
          {CONTEST_FILTERS.map((item) => (
            <TabsTrigger key={item.value} value={item.value}>
              {item.label}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-1" aria-label="赛事周期筛选">
          {CONTEST_DURATIONS.map((item) => (
            <Button
              key={item.value}
              variant={duration === item.value ? "secondary" : "ghost"}
              size="sm"
              aria-pressed={duration === item.value}
              onClick={() => patch("duration", item.value)}
            >
              {item.label}
            </Button>
          ))}
        </div>
        <SearchInput
          aria-label="搜索赛事"
          placeholder="搜索赛事名称"
          value={query}
          onChange={(event) => patch("q", event.target.value)}
          onClear={() => patch("q", "")}
          className="w-full sm:w-56"
        />
      </div>
      {contests.isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : contests.error ? (
        <ErrorState
          message={contests.error.message}
          onRetry={() => void contests.refetch()}
        />
      ) : list.length ? (
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          {list.map((contest) => (
            <ContestListCard key={contest.id} contest={contest} />
          ))}
        </div>
      ) : (
        <EmptyState
          message={
            query || duration !== "all"
              ? "没有匹配的赛事"
              : filter === "all"
                ? "还没有赛事"
                : "该状态下暂无赛事"
          }
        />
      )}
    </div>
  );
}
