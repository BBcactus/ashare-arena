/**
 * 选股弹窗（design §7.2/§7.3）：`mode="ask"` 一句话选股，`mode="manual"` 指标选股最小可用。
 *
 * ask 链路：输入一句话 → 选 agent → `POST /screen/requests` → 轮询到 parsed →
 * 条件区可改 → 「查询」把**编辑后的条件重建成 where**（不改 agent 返回的 query 本体）→
 * 结果落成本地动态分组（`screen-groups`）。
 *
 * 弹窗不关轮询就停：关闭弹窗不取消请求（design §7.2「关闭不取消」），
 * 重新打开同一块的组只是重新查询，不会再发请求。
 * 桌面 <640px 用 Sheet（底部抽屉），避免 375px 下弹窗溢出。
 */
import { useEffect, useRef, useState } from "react";
import { Loader2, RotateCw } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  AddConditionPicker,
  ConditionEditor,
  SectorKindControl,
  defaultCondition,
  usesSectorFields,
} from "@/components/screen/condition-editor";
import { AgentPicker } from "@/components/screen/agent-picker";
import { FieldCatalog } from "@/components/screen/field-catalog";
import {
  buildScreenQuery,
  conditionIssue,
  conditionText,
  moveCondition,
} from "@/lib/screen-conditions";
import {
  useCreateScreenRequest,
  useRetryScreenRequest,
  useScreenRequest,
} from "@/lib/screen-queries";
import type { MyAgent } from "@/lib/user-auth";
import type {
  ScreenCondition,
  ScreenFieldSpec,
  ScreenQueryDsl,
  ScreenRequestFact,
} from "@/lib/screen-types";
import { useAgentMe } from "@/lib/agent-queries";
import { useMediaQuery } from "@/lib/use-media-query";

const LOGIC_OPTIONS = [
  { value: "and" as const, label: "全部满足" },
  { value: "or" as const, label: "任一满足" },
];
const VIEW_OPTIONS = [
  { value: "conditions" as const, label: "条件" },
  { value: "catalog" as const, label: "字段目录" },
];

export interface SavedScreen {
  mode: "ask" | "manual";
  title: string;
  question: string;
  agentId: string | null;
  agentName: string | null;
  conditions: ScreenCondition[];
  query: ScreenQueryDsl;
  logic: "and" | "or";
}

export function ScreenDialog({
  open,
  onOpenChange,
  mode,
  agents,
  fields,
  onSaved,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode: "ask" | "manual";
  agents: MyAgent[];
  fields: ScreenFieldSpec[];
  onSaved: (saved: SavedScreen) => void;
}) {
  const isDesktop = useMediaQuery("(min-width: 640px)");
  const fieldMap = new Map(fields.map((field) => [field.name, field]));

  const [question, setQuestion] = useState("");
  const [agentId, setAgentId] = useState<string | null>(agents[0]?.agent_id ?? null);
  const [requestId, setRequestId] = useState<string | null>(null);
  const [draft, setDraft] = useState<ScreenCondition[]>([]);
  const [manual, setManual] = useState<ScreenCondition[]>([]);
  const [logic, setLogic] = useState<"and" | "or">("and");
  const [view, setView] = useState<"conditions" | "catalog">("conditions");
  const [sectorKind, setSectorKind] = useState<"concept" | "industry">("concept");
  const [localError, setLocalError] = useState<string | null>(null);
  const syncedRequest = useRef<string | null>(null);

  const createRequest = useCreateScreenRequest();
  const retryRequest = useRetryScreenRequest();
  const polled = useScreenRequest(requestId);
  const fact = polled.data?.fact ?? null;
  const online = useAgentMe(agentId);

  useEffect(() => {
    if (!open) return;
    // 每次打开都从空白开始：上一次的请求状态留在结果分组里，不在这里复用。
    setQuestion("");
    setRequestId(null);
    setDraft([]);
    setManual([]);
    setLogic("and");
    setView("conditions");
    setSectorKind("concept");
    setLocalError(null);
    syncedRequest.current = null;
  }, [open]);

  useEffect(() => {
    // agent 列表是异步加载的：加载完成后补一个默认选中，用户改过的选择不动。
    if (agentId && agents.some((agent) => agent.agent_id === agentId)) return;
    setAgentId(agents[0]?.agent_id ?? null);
  }, [agents, agentId]);

  useEffect(() => {
    // 只在「换了一条请求」时把 agent 解析结果灌进条件区，用户改过的条件不被轮询覆盖。
    if (!fact || fact.status !== "parsed") return;
    if (syncedRequest.current === fact.request_id) return;
    syncedRequest.current = fact.request_id;
    setDraft(fact.conditions ?? []);
  }, [fact]);

  const selectedAgent = agents.find((agent) => agent.agent_id === agentId) ?? null;
  const conditions = mode === "ask" ? draft : manual;
  const issues = conditions
    .map((condition) => conditionIssue(fieldMap.get(condition.field), condition))
    .filter((issue): issue is string => Boolean(issue));
  const canQuery = conditions.length > 0 && issues.length === 0;
  const canGenerate = question.trim().length > 0 && Boolean(agentId) && !createRequest.isPending;

  const startRequest = () => {
    if (!agentId) return;
    setLocalError(null);
    setDraft([]);
    syncedRequest.current = null;
    createRequest.mutate(
      { agentId, question: question.trim() },
      {
        onSuccess: (result) => setRequestId(result.fact?.request_id ?? null),
        onError: (error) =>
          setLocalError(error instanceof Error ? error.message : "发起选股请求失败"),
      },
    );
  };

  const retry = (source: ScreenRequestFact) => {
    setLocalError(null);
    retryRequest.mutate(source.request_id, {
      onSuccess: (result) => {
        setRequestId(result.fact?.request_id ?? null);
        setDraft([]);
        syncedRequest.current = null;
      },
      onError: (error) =>
        setLocalError(error instanceof Error ? error.message : "重试失败"),
    });
  };

  const submit = () => {
    if (!canQuery) return;
    const base = mode === "ask" ? fact?.query ?? null : null;
    const groupLogic = mode === "ask" ? "and" : logic;
    const usesSector = mode === "manual" && usesSectorFields(conditions, fieldMap);
    const query = buildScreenQuery(base, conditions, groupLogic, usesSector ? sectorKind : undefined);
    const title =
      mode === "ask"
        ? question.trim() || conditions.map((condition) => conditionText(fieldMap.get(condition.field), condition, fieldMap)).join(" · ")
        : conditions.map((condition) => conditionText(fieldMap.get(condition.field), condition, fieldMap)).join(" · ");
    onSaved({
      mode,
      title,
      question: mode === "ask" ? question.trim() : "",
      agentId: mode === "ask" ? agentId : null,
      agentName: mode === "ask" ? selectedAgent?.name ?? fact?.agent_name ?? null : null,
      conditions,
      query,
      logic: groupLogic,
    });
    onOpenChange(false);
  };

  const body = (
    <div className="flex min-h-0 flex-col gap-3 overflow-y-auto">
      {mode === "ask" ? (
        <>
          <Textarea
            value={question}
            onChange={(event) => {
              setQuestion(event.target.value);
              if (requestId) {
                // 改问法 = 新的一次请求，旧请求的解析结果不再适用。
                setRequestId(null);
                setDraft([]);
              }
            }}
            rows={2}
            maxLength={200}
            placeholder="量比大于2、涨幅小于5%、非ST、主板"
            className="resize-none"
          />
          <RequestStatus
            fact={fact}
            agentName={selectedAgent?.name ?? fact?.agent_name ?? null}
            loading={createRequest.isPending || retryRequest.isPending || polled.isFetching}
            error={localError}
            onRetry={retry}
            onNewQuestion={() => {
              setRequestId(null);
              setDraft([]);
              syncedRequest.current = null;
            }}
          />
          {conditions.length > 0 ? (
            <div className="flex flex-col gap-1.5">
              <ConditionEditor
                conditions={conditions}
                fields={fieldMap}
                onChange={(index, next) =>
                  setDraft((prev) => prev.map((item, i) => (i === index ? next : item)))
                }
                onRemove={(index) => setDraft((prev) => prev.filter((_, i) => i !== index))}
              />
              {issues.length > 0 ? (
                <span className="text-xs text-destructive">{issues[0]}</span>
              ) : null}
            </div>
          ) : null}
        </>
      ) : (
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl
              options={VIEW_OPTIONS}
              value={view}
              onValueChange={(next) => setView(next)}
            />
            {view === "conditions" ? (
              <>
                <SegmentedControl
                  options={LOGIC_OPTIONS}
                  value={logic}
                  onValueChange={(next) => setLogic(next)}
                />
                <SectorKindControl
                  conditions={manual}
                  fields={fieldMap}
                  value={sectorKind}
                  onChange={setSectorKind}
                />
              </>
            ) : null}
            <span className="ml-auto text-[11px] text-muted-foreground">
              {fields.length} 个字段
            </span>
          </div>
          {view === "catalog" ? (
            <FieldCatalog
              fields={fields}
              selected={new Set(manual.map((condition) => condition.field))}
              onAdd={(spec) =>
                setManual((prev) =>
                  prev.some((condition) => condition.field === spec.name)
                    ? prev
                    : [...prev, defaultCondition(spec)],
                )
              }
            />
          ) : (
            <div className="flex flex-col gap-2">
              {manual.length === 0 ? (
                <EmptyState inline message="还没有条件" action={false} />
              ) : (
                <ConditionEditor
                  conditions={manual}
                  fields={fieldMap}
                  onChange={(index, next) =>
                    setManual((prev) => prev.map((item, i) => (i === index ? next : item)))
                  }
                  onRemove={(index) => setManual((prev) => prev.filter((_, i) => i !== index))}
                  onMove={(index, delta) =>
                    setManual((prev) => moveCondition(prev, index, delta))
                  }
                />
              )}
              {issues.length > 0 ? (
                <span className="text-xs text-destructive">{issues[0]}</span>
              ) : null}
            </div>
          )}
        </div>
      )}
    </div>
  );

  const footer = (
    <div className="flex flex-wrap items-center gap-2">
      {mode === "ask" ? (
        <AgentPicker
          agents={agents}
          value={agentId}
          onChange={(next) => {
            setAgentId(next);
            setRequestId(null);
            setDraft([]);
          }}
          disabled={Boolean(requestId)}
        />
      ) : view === "catalog" ? (
        <Button variant="outline" onClick={() => setView("conditions")}>
          返回条件
        </Button>
      ) : (
        <AddConditionPicker
          fields={fields}
          onAdd={(spec) => setManual((prev) => [...prev, defaultCondition(spec)])}
        />
      )}
      {mode === "ask" && online.data ? (
        <span className="text-xs text-muted-foreground">
          {online.data.online ? "执行端在线" : "执行端离线，请求会排队"}
        </span>
      ) : null}
      <div className="ml-auto flex items-center gap-2">
        {mode === "ask" ? (
          <Button onClick={startRequest} disabled={!canGenerate}>
            {createRequest.isPending ? <Loader2 className="size-4 animate-spin" /> : null}
            生成
          </Button>
        ) : null}
        <Button onClick={submit} disabled={!canQuery}>
          查询
        </Button>
      </div>
    </div>
  );

  const title = mode === "ask" ? "一句话选股" : "指标选股";

  if (isDesktop) {
    return (
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="flex max-h-[85vh] max-w-2xl flex-col gap-4">
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
          </DialogHeader>
          {body}
          {footer}
        </DialogContent>
      </Dialog>
    );
  }

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="bottom" className="flex max-h-[90vh] flex-col gap-3">
        <SheetHeader>
          <SheetTitle>{title}</SheetTitle>
        </SheetHeader>
        {body}
        {footer}
      </SheetContent>
    </Sheet>
  );
}

/** 一句话请求的状态区：pending / parsed / rejected / expired / failed 五态，各有下一步。 */
function RequestStatus({
  fact,
  agentName,
  loading,
  error,
  onRetry,
  onNewQuestion,
}: {
  fact: ScreenRequestFact | null;
  agentName: string | null;
  loading: boolean;
  error: string | null;
  onRetry: (fact: ScreenRequestFact) => void;
  onNewQuestion: () => void;
}) {
  if (error) {
    return <span className="text-xs text-destructive">{error}</span>;
  }
  if (!fact) return null;

  if (fact.status === "pending" && !fact.is_expired) {
    // 服务端 pending 有效期 10 分钟（`expires_at`）；这里按剩余时间显示，不写死数字。
    const minutesLeft = Math.max(
      1,
      Math.round((new Date(fact.expires_at).getTime() - Date.now()) / 60_000),
    );
    return (
      <div className="flex flex-col gap-2 rounded-lg border px-3 py-2">
        <div className="flex items-center gap-2 text-sm">
          {loading ? <Loader2 className="size-3.5 animate-spin" /> : null}
          已发给 {agentName ?? fact.agent_name ?? "agent"}，等它解析
        </div>
        <Skeleton className="h-6 w-2/3" />
        <Skeleton className="h-6 w-1/2" />
        {fact.agent_online ? null : (
          <span className="text-xs text-muted-foreground">
            agent 不在线，请求已排队（{minutesLeft} 分钟后过期）
          </span>
        )}
      </div>
    );
  }

  if (fact.status === "parsed") {
    if (fact.conditions.length === 0) {
      return <span className="text-xs text-muted-foreground">{fact.note || "agent 没给出可执行的条件"}</span>;
    }
    return null;
  }

  if (fact.status === "rejected") {
    return (
      <div className="flex flex-col gap-2 rounded-lg border px-3 py-2 text-sm">
        <span>没解析成条件：{fact.unparsed.join("；") || fact.note || "看不懂这句话"}</span>
        <div className="flex gap-2">
          <Button variant="outline" size="sm" onClick={onNewQuestion}>
            换一种说法
          </Button>
          <Button variant="ghost" size="sm" onClick={() => onRetry(fact)}>
            <RotateCw className="size-3.5" />
            重试
          </Button>
        </div>
      </div>
    );
  }

  // expired / failed：可重试（服务端只允许 expired/failed/rejected 重试）
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2 text-sm">
      <span>{fact.is_expired || fact.status === "expired" ? "请求已过期" : fact.note || "agent 处理失败"}</span>
      <Button variant="outline" size="sm" onClick={() => onRetry(fact)}>
        <RotateCw className="size-3.5" />
        重试
      </Button>
    </div>
  );
}
