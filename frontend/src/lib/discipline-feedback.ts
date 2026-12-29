/**
 * 纪律反馈请求体：纯逻辑独立于 React Query，node:test 可直接跑。
 */
export type DisciplineFeedbackOutcome =
  | "evidence"
  | "counterexample"
  | "cleared_counterexample"
  | "correction";

export interface DisciplineFeedbackInput {
  outcome: DisciplineFeedbackOutcome;
  summary?: string;
  counterexample?: string;
  clear_all?: boolean;
  correction?: string;
  run_id?: string;
  evidence_refs?: string[];
  confidence?: number;
  patch?: { title?: string };
}

export interface DisciplineFeedbackDraft {
  outcome: DisciplineFeedbackOutcome;
  text: string;
  runId: string;
  clearAll: boolean;
}

/** 反馈框的校验与请求体只此一份。 */
export function disciplineFeedbackError(draft: DisciplineFeedbackDraft): string | null {
  if (draft.outcome !== "cleared_counterexample" && !draft.text.trim()) {
    return draft.outcome === "counterexample" ? "写一句反例" : "写一句这次观察到的结果或反例";
  }
  if (draft.outcome === "cleared_counterexample" && !draft.clearAll) {
    return "勾选「清除全部反例」";
  }
  return null;
}

export function buildDisciplineFeedbackInput(
  draft: DisciplineFeedbackDraft,
): DisciplineFeedbackInput {
  const text = draft.text.trim();
  const input: DisciplineFeedbackInput = {
    outcome: draft.outcome,
    run_id: draft.runId.trim(),
  };
  if (draft.outcome === "counterexample") input.counterexample = text;
  else if (draft.outcome === "correction") {
    input.correction = text;
    // 「直接纠正」必须真的改掉习惯：只追加一条纠正记录，旧标题仍会被自动注入。
    input.patch = { title: text };
  } else if (draft.outcome === "evidence") input.summary = text;
  else input.clear_all = draft.clearAll;
  return input;
}
