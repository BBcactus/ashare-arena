/**
 * 轮次失败的结构化口径（事件流 `error` payload 与历史消息 `meta.failure` 共用）。
 *
 * `code` 是服务端 / listener 给的错误类别（quota / rate_limit / auth / timeout /
 * cancelled / session_gone / token_cutoff / …）；`prompt_submitted` / `uncertain`
 * 标明 provider 是否已经收到 prompt——**已提交后失败不能当成「再发一次没关系」**，
 * 恢复入口必须先向用户说明结果不确定。
 */
export interface MessageFailure {
  code: string;
  reason: string;
  retryable: boolean;
  /** prompt 已交给 provider（`session/prompt` 已发出） */
  prompt_submitted: boolean;
  /** 最终结果不确定：禁止静默重投，恢复必须由用户显式确认 */
  uncertain: boolean;
  cancelled: boolean;
  timed_out: boolean;
  stopped: boolean;
  token_cutoff: boolean;
  /** 失败前已流出的半截正文（保留可见，不当作完整回答） */
  partial_text?: string;
}

const CATEGORY_LABELS: Record<string, string> = {
  quota: "额度不足",
  rate_limit: "触发限流",
  auth: "认证失败",
  timeout: "执行超时",
  soft_timeout: "软超时",
  cancelled: "已中断",
  session_gone: "会话已失效",
  crash: "执行崩溃",
  protocol: "协议错误",
  model_override_invalid: "模型覆盖已失效",
  token_cutoff: "超出 token 上限",
  listener_stopped: "listener 已停止",
  unexecuted: "未执行",
  no_output: "无可用输出",
  uncertain: "结果不确定",
};

function str(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function bool(value: unknown): boolean {
  return value === true;
}

/** 把事件 payload / `meta.failure` 归一成 `MessageFailure`；脏数据返回 null。 */
export function parseMessageFailure(raw: unknown): MessageFailure | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const rawReason =
    str(record.reason) ||
    str(record.message) ||
    str(record.content) ||
    str(record.partial_text);
  const rawCode = str(record.code) || str(record.failure_code);
  const flags = [
    "cancelled",
    "timed_out",
    "stopped",
    "token_cutoff",
    "prompt_submitted",
    "prompt_started",
    "uncertain",
    "retryable",
  ];
  if (!rawReason && !rawCode && !flags.some((key) => bool(record[key]))) {
    return null;
  }
  const reason = rawReason || "执行失败";
  const code =
    rawCode ||
    (bool(record.cancelled)
      ? "cancelled"
      : bool(record.timed_out)
        ? "timeout"
        : "error");
  const promptSubmitted =
    bool(record.prompt_submitted) || bool(record.prompt_started);
  const partialText = str(record.partial_text);
  return {
    code,
    reason,
    retryable: bool(record.retryable),
    prompt_submitted: promptSubmitted,
    uncertain: bool(record.uncertain) || promptSubmitted,
    cancelled: bool(record.cancelled) || code === "cancelled",
    timed_out:
      bool(record.timed_out) ||
      code === "timeout" ||
      code === "soft_timeout",
    stopped: bool(record.stopped) || code === "listener_stopped",
    token_cutoff: bool(record.token_cutoff) || code === "token_cutoff",
    ...(partialText ? { partial_text: partialText } : {}),
  };
}

/** 给用户看的失败类别：保留服务端 code 的语义，未知 code 原样展示。 */
export function failureCategoryLabel(code: string): string {
  const normalized = code.trim().toLowerCase();
  if (!normalized || normalized === "error") return "执行失败";
  return CATEGORY_LABELS[normalized] ?? normalized;
}

export function failureHeadline(failure: MessageFailure): string {
  if (failure.cancelled) return "已中断";
  if (failure.timed_out) return "超时已中止";
  if (failure.code === "quota") return "本轮失败 · 额度不足";
  if (failure.code === "rate_limit") return "本轮失败 · 触发限流";
  return "本轮失败";
}

/** 覆盖已失效（后端 `model_override_invalid`）：需要选择器重选或清除覆盖，不能原样重发。 */
export function isModelOverrideInvalid(
  failure: Pick<MessageFailure, "code"> | null | undefined,
): boolean {
  return failure?.code === "model_override_invalid";
}

/** 恢复前的确定性提示：prompt 已提交时绝不能写成「失败后重试即可」。 */
export function failureRecoveryNotice(failure: MessageFailure): string {
  if (failure.uncertain || failure.prompt_submitted) {
    return "provider 可能已接收本轮 prompt，最终结果不确定；系统不会自动重投。确认后才会重新发送，可能重复执行。";
  }
  return "本轮未确认得到 provider 结果；确认后才会重新发送这条消息。";
}

/** 把失败消息（`meta.failure` 或流状态里的 failure）转成统一结构。 */
export function failureFromMessageMeta(
  meta: Record<string, unknown> | null | undefined,
): MessageFailure | null {
  return parseMessageFailure(meta?.failure);
}

export interface RecoveryPromptItem {
  role?: string;
  sender?: string;
  content: string;
  batch_id?: string | null;
}

/**
 * 找到失败轮对应的原始用户输入（显式恢复时重发用）。
 *
 * 优先同 `batch_id` 的 user 消息；规则唤醒等没有 user 消息时回退到失败消息之前
 * 最近一条 user 消息。只有附件没有正文（占位 `[附件]`）时返回 null——附件不能
 * 凭历史快照重发。
 */
export function originalPromptForFailure<T extends RecoveryPromptItem>(
  items: ReadonlyArray<T>,
  index: number,
): string | null {
  const isUser = (item: T) => item.role === "user" || item.sender === "user";
  const failure = items[index];
  if (!failure) return null;
  const usable = (item: T | undefined) => {
    if (!item || !isUser(item)) return null;
    const content = item.content?.trim() ?? "";
    if (!content || content === "[附件]") return null;
    return content;
  };
  if (failure.batch_id) {
    const sameBatch = items.find(
      (item) => item.batch_id === failure.batch_id && isUser(item),
    );
    const content = usable(sameBatch);
    if (content) return content;
  }
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    const content = usable(items[cursor]);
    if (content) return content;
  }
  return null;
}
