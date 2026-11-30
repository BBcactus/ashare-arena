import type { Contest } from "@/lib/competition-types";
import { ContestInfo } from "@/components/arena/contest-info";

/** 第二层规则摘要，复用赛事规则标签展示。 */
export function ContestRuleSummary({ contest }: { contest: Contest }) {
  return <ContestInfo contest={contest} />;
}
