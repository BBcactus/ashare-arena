import { useState } from "react";
import { CheckCircle2, Pencil, Plus, ShieldAlert, XCircle } from "lucide-react";

import { formatRecordTime } from "@/components/agents/agent-record-sheet";
import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { disciplineStanding } from "@/lib/discipline-status";
import {
  CONFIRMATION_LABEL,
  DISCIPLINE_CATEGORY_LABEL,
  DISCIPLINE_KIND_LABEL,
  SCENE_LABEL,
  useAgentDisciplines,
  useCreateDiscipline,
  useRecordDisciplineFeedback,
  useUpdateDiscipline,
  useWithdrawDiscipline,
  type DisciplineCreateInput,
  type DisciplineFeedbackInput,
  type DisciplineItem,
  type DisciplinePatchInput,
} from "@/lib/disciplines";
import type { AgentId } from "@/lib/identity-ids";
import { describeRule, useAgentTradeRules } from "@/lib/trade-rules";

const KIND_ORDER = [
  "active_constraint",
  "check_habit",
  "core_reminder",
  "review_suggestion",
];
const SCENES = ["screen", "buy", "review"];
const CHECK_NAME = "limit_up_seal_within";
const STATUS_LABEL: Record<string, string> = {
  hit: "命中",
  complete_no_hit: "完整无命中",
  unknown: "资料不足",
};

interface FormState {
  kind: string;
  title: string;
  scenes: string[];
  reason: string;
  counterexample: string;
  evidence: string;
  check: boolean;
  days: string;
  minTimes: string;
  ruleId: string;
  expiresOn: string;
  invalidWhen: string;
  scopeAccount: string;
  scopeStrategy: string;
}

const EMPTY_FORM: FormState = {
  kind: "core_reminder",
  title: "",
  scenes: ["screen", "buy"],
  reason: "",
  counterexample: "",
  evidence: "",
  check: false,
  days: "60",
  minTimes: "1",
  ruleId: "",
  expiresOn: "",
  invalidWhen: "",
  scopeAccount: "",
  scopeStrategy: "",
};

function formFrom(item: DisciplineItem): FormState {
  return {
    kind: item.kind,
    title: item.title,
    scenes: item.scenes,
    reason: item.reason,
    counterexample: item.counterexample,
    evidence: item.evidence.join("\n"),
    check: item.check === CHECK_NAME,
    days: String(item.check_params.days ?? 60),
    minTimes: String(item.check_params.min_times ?? 1),
    ruleId: item.rule_id ? String(item.rule_id) : "",
    expiresOn: item.expires_on ?? "",
    invalidWhen: item.invalid_when,
    scopeAccount: item.scope.account ?? "",
    scopeStrategy: item.scope.strategy ?? "",
  };
}

function toPayload(form: FormState): DisciplineCreateInput {
  const payload: DisciplineCreateInput = {
    kind: form.kind,
    title: form.title.trim(),
    scenes: form.scenes,
    reason: form.reason.trim(),
    counterexample: form.counterexample.trim(),
    evidence: form.evidence
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean),
    expires_on: form.expiresOn || null,
    invalid_when: form.invalidWhen.trim(),
  };
  const scope: Record<string, string> = {};
  if (form.scopeAccount.trim()) scope.account = form.scopeAccount.trim();
  if (form.scopeStrategy.trim()) scope.strategy = form.scopeStrategy.trim();
  if (Object.keys(scope).length > 0) payload.scope = scope;
  if (form.kind === "check_habit" && form.check) {
    payload.check = CHECK_NAME;
    payload.check_params = {
      days: Number(form.days),
      min_times: Number(form.minTimes),
    };
  }
  if (form.kind === "active_constraint") {
    payload.rule_id = form.ruleId.trim();
  }
  return payload;
}

function statusBadge(item: DisciplineItem) {
  const standing = disciplineStanding(item);
  return (
    <Badge variant={standing.variant} className="text-[10px]">
      {standing.label}
    </Badge>
  );
}

function sourceText(item: DisciplineItem) {
  const base =
    item.source === "owner" ? "用户设置" : item.source === "review" ? "复盘提出" : "Agent 自设";
  return item.source_ref ? `${base} · ${item.source_ref}` : base;
}

/** 「纪律与习惯」：复盘建议 / 核心提醒 / 检查习惯 / 有效约束，owner 可确认、修改、撤销。 */
export function DisciplinePanel({ agentId }: { agentId: AgentId }) {
  const query = useAgentDisciplines(agentId);
  const rulesQuery = useAgentTradeRules(agentId);
  const create = useCreateDiscipline(agentId);
  const update = useUpdateDiscipline(agentId);
  const withdraw = useWithdrawDiscipline(agentId);
  const feedback = useRecordDisciplineFeedback(agentId);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [withdrawing, setWithdrawing] = useState<DisciplineItem | null>(null);
  const [rejecting, setRejecting] = useState<DisciplineItem | null>(null);
  const [feedbackFor, setFeedbackFor] = useState<DisciplineItem | null>(null);
  const [feedbackOutcome, setFeedbackOutcome] =
    useState<DisciplineFeedbackInput["outcome"]>("evidence");
  const [feedbackText, setFeedbackText] = useState("");
  const [feedbackRunId, setFeedbackRunId] = useState("");
  const [feedbackClearAll, setFeedbackClearAll] = useState(false);

  const items = query.data?.items ?? [];
  const failures = query.data?.preparation_failures ?? [];
  const rules = rulesQuery.data?.rules ?? [];
  const ownerRules = rules.filter((r) => r.source === "owner");

  const openCreate = () => {
    setEditingId(null);
    setForm(EMPTY_FORM);
    setError(null);
    setDialogOpen(true);
  };

  const openEdit = (item: DisciplineItem) => {
    setEditingId(item.id);
    setForm(formFrom(item));
    setError(null);
    setDialogOpen(true);
  };

  const save = async () => {
    const payload = toPayload(form);
    if (!payload.title) {
      setError("标题不能为空");
      return;
    }
    if (payload.scenes.length === 0) {
      setError("至少选择一个作用场景");
      return;
    }
    if (payload.kind === "active_constraint" && !payload.rule_id) {
      setError("有效约束必须引用一条交易规则");
      return;
    }
    setPending(true);
    setError(null);
    try {
      if (editingId) {
        await update.mutateAsync({
          itemId: editingId,
          patch: payload as DisciplinePatchInput,
        });
      } else {
        await create.mutateAsync(payload);
      }
      setDialogOpen(false);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  const confirm = async (item: DisciplineItem) => {
    setError(null);
    try {
      await update.mutateAsync({
        itemId: item.id,
        patch: { status: "active", confirmation_level: "owner_confirmed" },
      });
    } catch (cause) {
      setError((cause as Error).message);
    }
  };

  const doReject = async () => {
    if (!rejecting) return;
    setPending(true);
    setError(null);
    try {
      await update.mutateAsync({ itemId: rejecting.id, patch: { status: "rejected" } });
      setRejecting(null);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  const doFeedback = async () => {
    if (!feedbackFor) return;
    if (!feedbackText.trim()) {
      setError("写一句这次观察到的结果或反例");
      return;
    }
    setPending(true);
    setError(null);
    try {
      const input: DisciplineFeedbackInput = {
        outcome: feedbackOutcome,
        run_id: feedbackRunId.trim(),
      };
      if (feedbackOutcome === "counterexample") input.counterexample = feedbackText.trim();
      else if (feedbackOutcome === "correction") input.correction = feedbackText.trim();
      else input.summary = feedbackText.trim();
      if (feedbackOutcome === "cleared_counterexample") input.clear_all = feedbackClearAll;
      await feedback.mutateAsync({ itemId: feedbackFor.id, input });
      setFeedbackFor(null);
      setFeedbackText("");
      setFeedbackRunId("");
      setFeedbackClearAll(false);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  const doWithdraw = async () => {
    if (!withdrawing) return;
    setPending(true);
    setError(null);
    try {
      await withdraw.mutateAsync(withdrawing.id);
      setWithdrawing(null);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">纪律与习惯</CardTitle>
        <Button size="sm" variant="outline" onClick={openCreate}>
          <Plus />
          新建
        </Button>
      </CardHeaderRow>
      <CardContent className="space-y-4">
        {error && !dialogOpen && !withdrawing ? (
          <p className="text-xs text-destructive">{error}</p>
        ) : null}
        {failures[0] ? (
          <p className="text-[11px] text-destructive">
            最近自动准备失败：
            {formatRecordTime(failures[0].prepared_at)} ·{" "}
            {SCENE_LABEL[failures[0].scene ?? ""] ?? failures[0].scene} ·{" "}
            {failures[0].error_type}
            {failures.length > 1 ? ` · 共 ${failures.length} 次` : ""}
          </p>
        ) : null}
        {query.isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : query.error ? (
          <p className="text-xs text-destructive">{(query.error as Error).message}</p>
        ) : items.length === 0 ? (
          <EmptyState
            inline
            message="还没有纪律或习惯；复盘时 agent 可以用 discipline_propose 提出待验证项。"
          />
        ) : (
          KIND_ORDER.map((kind) => {
            const group = items.filter((item) => item.kind === kind);
            if (group.length === 0) return null;
            return (
              <section key={kind} className="space-y-2">
                <div className="flex items-center justify-between">
                  <h3 className="text-xs font-medium text-muted-foreground">
                    {DISCIPLINE_KIND_LABEL[kind] ?? kind}
                  </h3>
                  <span className="text-[11px] tabular-nums text-muted-foreground">
                    {group.length}
                  </span>
                </div>
                <ul className="space-y-2">
                  {group.map((item) => {
                    const latest = item.recent_checks[0];
                    const latestPreparation = item.recent_preparations?.[0];
                    const ownerMaintained =
                      item.source === "owner" || Boolean(item.confirmed_by);
                    return (
                      <li key={item.id} className="rounded-md border p-3">
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              {item.kind === "active_constraint" ? (
                                <ShieldAlert className="size-3.5 text-muted-foreground" />
                              ) : (
                                <CheckCircle2 className="size-3.5 text-muted-foreground" />
                              )}
                              <span className="text-sm font-medium">{item.title}</span>
                              {statusBadge(item)}
                            </div>
                            <p className="text-[11px] text-muted-foreground">
                              {DISCIPLINE_CATEGORY_LABEL[item.category] ?? item.category} ·{" "}
                              {item.scene_labels.join("、") || "全部场景"} · {sourceText(item)} ·{" "}
                              {CONFIRMATION_LABEL[item.confirmation_level] ??
                                item.confirmation_label}
                              {item.confirmation_level === "agent_inferred"
                                ? ""
                                : ` · 置信度 ${Math.round((item.confidence ?? 1) * 100)}%`}{" "}
                              · v{item.version}
                              {item.expires_on ? ` · 到期 ${item.expires_on}` : ""}
                            </p>
                            {Object.keys(item.scope).length > 0 ? (
                              <p className="text-[11px] text-muted-foreground">
                                作用域：
                                {Object.entries(item.scope)
                                  .map(([key, value]) => `${key}=${value}`)
                                  .join(" · ")}
                              </p>
                            ) : null}
                          </div>
                          <div className="flex shrink-0 items-center gap-1">
                            {!ownerMaintained && item.status === "active" && (
                              <>
                                <Button
                                  size="sm"
                                  variant="outline"
                                  onClick={() => void confirm(item)}
                                >
                                  确认
                                </Button>
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  onClick={() => setRejecting(item)}
                                >
                                  打回
                                </Button>
                              </>
                            )}
                            {item.status === "active" && (
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() => {
                                  setError(null);
                                  setFeedbackFor(item);
                                  setFeedbackOutcome(
                                    item.counterexamples.length ? "cleared_counterexample" : "evidence",
                                  );
                                }}
                              >
                                反馈
                              </Button>
                            )}
                            {item.status === "active" && (
                              <>
                                <Button
                                  size="icon"
                                  variant="ghost"
                                  aria-label="修改纪律"
                                  onClick={() => openEdit(item)}
                                >
                                  <Pencil className="size-3.5" />
                                </Button>
                                <Button
                                  size="icon"
                                  variant="ghost"
                                  aria-label="撤销纪律"
                                  onClick={() => {
                                    setError(null);
                                    setWithdrawing(item);
                                  }}
                                >
                                  <XCircle className="size-3.5" />
                                </Button>
                              </>
                            )}
                          </div>
                        </div>
                        {item.reason ? (
                          <p className="mt-2 text-xs text-muted-foreground">{item.reason}</p>
                        ) : null}
                        {item.counterexample ? (
                          <p className="mt-1 text-[11px] text-muted-foreground">
                            反例：{item.counterexample}
                          </p>
                        ) : null}
                        {item.counterexamples.length > 0 ? (
                          <div className="mt-1 space-y-0.5 text-[11px] text-destructive">
                            {item.counterexamples.map((entry, index) => (
                              <p key={`${item.id}-counter-${index}`}>观测反例：{entry}</p>
                            ))}
                          </div>
                        ) : null}
                        {item.invalid_when ? (
                          <p className="mt-1 text-[11px] text-muted-foreground">
                            失效条件：{item.invalid_when}
                          </p>
                        ) : null}
                        {item.evidence_refs.length > 0 ? (
                          <p className="mt-1 break-all font-mono text-[10px] text-muted-foreground">
                            过程证据：{item.evidence_refs.join(" · ")}
                          </p>
                        ) : null}
                        {item.check ? (
                          <p className="mt-1 text-[11px] text-muted-foreground">
                            检查：近 {item.check_params.days ?? 60} 个已结束交易日收盘涨停 ≥
                            {item.check_params.min_times ?? 1} 次
                          </p>
                        ) : null}
                        {item.rule ? (
                          <p className="mt-1 text-[11px] text-muted-foreground">
                            引用规则：{[item.rule.label, describeRule(item.rule)]
                              .filter(Boolean)
                              .join(" · ")}
                            {item.rule.enabled ? "" : "（已停用）"}
                          </p>
                        ) : item.rule_missing ? (
                          <p className="mt-1 text-[11px] text-destructive">引用的规则已不存在</p>
                        ) : null}
                        {latestPreparation ? (
                          <p className="mt-1 text-[11px] tabular-nums text-muted-foreground">
                            最近{latestPreparation.automatic ? "自动注入" : "手动准备"}：
                            {formatRecordTime(latestPreparation.prepared_at)} ·{" "}
                            {SCENE_LABEL[latestPreparation.scene ?? ""] ??
                              latestPreparation.scene}
                            {latestPreparation.trigger
                              ? ` · ${latestPreparation.trigger}`
                              : ""}
                          </p>
                        ) : null}
                        {latest ? (
                          <p className="mt-1 text-[11px] tabular-nums text-muted-foreground">
                            最近复核{latest.automatic || latest.trigger === "automatic"
                              ? "（自动）"
                              : latest.trigger === "manual"
                                ? "（手动）"
                                : ""}{" "}
                            {formatRecordTime(latest.checked_at)} ·{" "}
                            {SCENE_LABEL[latest.scene ?? ""] ?? latest.scene} {latest.code} ·{" "}
                            {STATUS_LABEL[latest.status ?? ""] ?? latest.status}
                            {latest.gap ? `（${latest.gap}）` : ""}
                          </p>
                        ) : item.status === "active" ? (
                          <p className="mt-1 text-[11px] text-muted-foreground">尚未复核</p>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              </section>
            );
          })
        )}
      </CardContent>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-h-[90vh] max-w-xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editingId ? "修改纪律" : "新建纪律"}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <Label htmlFor="discipline-kind">类型</Label>
                <Select
                  id="discipline-kind"
                  value={form.kind}
                  onChange={(event) =>
                    setForm((prev) => ({ ...prev, kind: event.target.value }))
                  }
                >
                  {KIND_ORDER.map((kind) => (
                    <option key={kind} value={kind}>
                      {DISCIPLINE_KIND_LABEL[kind]}
                    </option>
                  ))}
                </Select>
              </div>
              <div className="space-y-1">
                <Label htmlFor="discipline-expires">到期日</Label>
                <Input
                  id="discipline-expires"
                  type="date"
                  value={form.expiresOn}
                  onChange={(event) =>
                    setForm((prev) => ({ ...prev, expiresOn: event.target.value }))
                  }
                />
              </div>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <Label htmlFor="discipline-account">限定账户（可选）</Label>
                <Input
                  id="discipline-account"
                  value={form.scopeAccount}
                  onChange={(event) =>
                    setForm((prev) => ({ ...prev, scopeAccount: event.target.value }))
                  }
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="discipline-strategy">限定策略（可选）</Label>
                <Input
                  id="discipline-strategy"
                  value={form.scopeStrategy}
                  onChange={(event) =>
                    setForm((prev) => ({ ...prev, scopeStrategy: event.target.value }))
                  }
                />
              </div>
            </div>
            <div className="space-y-1">
              <Label htmlFor="discipline-title">标题</Label>
              <Input
                id="discipline-title"
                value={form.title}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, title: event.target.value }))
                }
              />
            </div>
            <fieldset className="space-y-1">
              <legend className="text-sm font-medium">作用场景</legend>
              <div className="flex flex-wrap gap-4">
                {SCENES.map((scene) => (
                  <label key={scene} className="flex items-center gap-1.5 text-sm">
                    <Checkbox
                      checked={form.scenes.includes(scene)}
                      onChange={(event) =>
                        setForm((prev) => ({
                          ...prev,
                          scenes: event.target.checked
                            ? [...prev.scenes, scene]
                            : prev.scenes.filter((s) => s !== scene),
                        }))
                      }
                    />
                    {SCENE_LABEL[scene]}
                  </label>
                ))}
              </div>
            </fieldset>
            {form.kind === "check_habit" ? (
              <div className="space-y-2 rounded-md border p-3">
                <label className="flex items-center gap-1.5 text-sm">
                  <Checkbox
                    checked={form.check}
                    onChange={(event) =>
                      setForm((prev) => ({ ...prev, check: event.target.checked }))
                    }
                  />
                  选股与买入前检查近 N 日收盘涨停
                </label>
                {form.check ? (
                  <div className="grid grid-cols-2 gap-3">
                    <div className="space-y-1">
                      <Label htmlFor="discipline-days">交易日数</Label>
                      <Input
                        id="discipline-days"
                        type="number"
                        min={1}
                        max={250}
                        value={form.days}
                        onChange={(event) =>
                          setForm((prev) => ({ ...prev, days: event.target.value }))
                        }
                      />
                    </div>
                    <div className="space-y-1">
                      <Label htmlFor="discipline-times">最少次数</Label>
                      <Input
                        id="discipline-times"
                        type="number"
                        min={1}
                        max={20}
                        value={form.minTimes}
                        onChange={(event) =>
                          setForm((prev) => ({ ...prev, minTimes: event.target.value }))
                        }
                      />
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}
            {form.kind === "active_constraint" ? (
              <div className="space-y-1">
                <Label htmlFor="discipline-rule">引用规则</Label>
                <Select
                  id="discipline-rule"
                  value={form.ruleId}
                  onChange={(event) =>
                    setForm((prev) => ({ ...prev, ruleId: event.target.value }))
                  }
                >
                  <option value="">选择一条规则</option>
                  {ownerRules.map((rule) => (
                    <option key={rule.id ?? 0} value={String(rule.id ?? "")}>
                      {rule.label} · {describeRule(rule)}
                    </option>
                  ))}
                </Select>
              </div>
            ) : null}
            <div className="space-y-1">
              <Label htmlFor="discipline-reason">原因</Label>
              <Textarea
                id="discipline-reason"
                value={form.reason}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, reason: event.target.value }))
                }
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="discipline-invalid-when">失效条件</Label>
              <Textarea
                id="discipline-invalid-when"
                value={form.invalidWhen}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, invalidWhen: event.target.value }))
                }
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="discipline-counterexample">反例</Label>
              <Textarea
                id="discipline-counterexample"
                value={form.counterexample}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, counterexample: event.target.value }))
                }
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="discipline-evidence">证据（每行一条）</Label>
              <Textarea
                id="discipline-evidence"
                value={form.evidence}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, evidence: event.target.value }))
                }
              />
            </div>
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialogOpen(false)}>
              取消
            </Button>
            <Button disabled={pending} onClick={() => void save()}>
              {pending ? "保存中…" : editingId ? "保存" : "创建"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={rejecting !== null} onOpenChange={(open) => !open && setRejecting(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>打回候选 · {rejecting?.title}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            打回后该候选不再出现在场景准备里，agent 也不能用同一 id 自动重新提出；需要新的证据时重新建。
          </p>
          {error ? <p className="text-xs text-destructive">{error}</p> : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRejecting(null)}>
              取消
            </Button>
            <Button variant="destructive" disabled={pending} onClick={() => void doReject()}>
              {pending ? "打回中…" : "确认打回"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={feedbackFor !== null} onOpenChange={(open) => !open && setFeedbackFor(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>记录反馈 · {feedbackFor?.title}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1">
              <Label htmlFor="feedback-outcome">反馈类型</Label>
              <Select
                id="feedback-outcome"
                value={feedbackOutcome}
                onChange={(event) =>
                  setFeedbackOutcome(event.target.value as DisciplineFeedbackInput["outcome"])
                }
              >
                <option value="evidence">证据 / 检查结果</option>
                <option value="counterexample">观测反例（暂停生效）</option>
                <option value="cleared_counterexample">清除反例</option>
                <option value="correction">直接纠正习惯</option>
              </Select>
            </div>
            {feedbackOutcome === "cleared_counterexample" ? (
              <label className="flex items-center gap-1.5 text-sm">
                <Checkbox
                  checked={feedbackClearAll}
                  onChange={(event) => setFeedbackClearAll(event.target.checked)}
                />
                清除全部反例
              </label>
            ) : (
              <div className="space-y-1">
                <Label htmlFor="feedback-text">
                  {feedbackOutcome === "counterexample"
                    ? "反例"
                    : feedbackOutcome === "correction"
                      ? "纠正后的结论"
                      : "这次观察到的结果"}
                </Label>
                <Textarea
                  id="feedback-text"
                  value={feedbackText}
                  onChange={(event) => setFeedbackText(event.target.value)}
                />
              </div>
            )}
            <div className="space-y-1">
              <Label htmlFor="feedback-run">运行 id（可选）</Label>
              <Input
                id="feedback-run"
                value={feedbackRunId}
                onChange={(event) => setFeedbackRunId(event.target.value)}
              />
            </div>
          </div>
          {error ? <p className="text-xs text-destructive">{error}</p> : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setFeedbackFor(null)}>
              取消
            </Button>
            <Button disabled={pending} onClick={() => void doFeedback()}>
              {pending ? "记录中…" : "记录"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={withdrawing !== null} onOpenChange={(open) => !open && setWithdrawing(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>撤销纪律 · {withdrawing?.title}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            撤销后该记录保留为 tombstone，场景读取不再生效，复盘也不能重新激活。
          </p>
          {error ? <p className="text-xs text-destructive">{error}</p> : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setWithdrawing(null)}>
              取消
            </Button>
            <Button variant="destructive" disabled={pending} onClick={() => void doWithdraw()}>
              {pending ? "撤销中…" : "确认撤销"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
