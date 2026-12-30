/**
 * 风格评估展示口径（纯函数，只读、只反馈事实）。
 *
 * 规则：
 * - 只展示服务端给出的模式/状态/样本量/置信度/指标/导师映射说明；
 * - 导师相似度仅在 `status === "computed"` 且数值存在时显示百分比，其余一律显示状态说明；
 * - 不生成任何交易建议或优劣评价文案。
 */

export interface StyleDeclaredShape {
  readonly declared?: boolean;
  readonly labels?: readonly string[];
  readonly keywords?: readonly string[];
  readonly source?: string | null;
}

export interface StyleMentorShape {
  readonly alias: string | null;
  readonly similarity: number | null;
  readonly status: string;
  readonly note?: string | null;
  readonly profile?: {
    readonly mentor_alias?: string | null;
    readonly seat_code?: string | null;
    readonly seat_name?: string | null;
    readonly source?: string | null;
    readonly confidence?: number | null;
    readonly coverage_start?: string | null;
    readonly coverage_end?: string | null;
    readonly notes?: string | null;
  } | null;
}

export interface StyleMetricRow {
  readonly key: string;
  readonly label: string;
  readonly value: string;
}

const MODE_LABELS: Record<string, string> = {
  apprentice: "学徒模仿",
  self_created: "自创",
  hybrid: "混合",
  incubating: "孵化中",
};

const STATUS_LABELS: Record<string, string> = {
  incubating: "孵化中（不评分）",
  pending: "待计算",
  insufficient_sample: "样本不足",
  evaluated: "已评估",
};

const SIMILARITY_LABELS: Record<string, string> = {
  computed: "已计算",
  unmapped: "未映射",
  low_confidence: "映射置信度低",
  disabled: "未启用",
  not_applicable: "不适用",
  insufficient_sample: "样本不足",
  insufficient_profile: "基准特征不足",
  out_of_coverage: "超出覆盖区间",
};

const METRIC_SPECS: readonly {
  readonly key: string;
  readonly label: string;
  readonly kind: "pct" | "num" | "int" | "ratio" | "text";
}[] = [
  { key: "return_pct", label: "窗口收益", kind: "pct" },
  { key: "max_drawdown", label: "最大回撤", kind: "pct" },
  { key: "volatility", label: "波动率", kind: "pct" },
  { key: "win_rate", label: "胜率", kind: "pct" },
  { key: "turnover", label: "换手", kind: "ratio" },
  { key: "trade_count", label: "成交笔数", kind: "int" },
  { key: "trade_frequency_per_day", label: "日均成交", kind: "num" },
  { key: "avg_holding_days", label: "平均持仓天数", kind: "num" },
  { key: "position_concentration", label: "持仓集中度", kind: "num" },
  { key: "position_ratio", label: "仓位比例", kind: "num" },
  { key: "chasing_score", label: "追涨倾向", kind: "num" },
  { key: "dip_buy_score", label: "低吸倾向", kind: "num" },
  { key: "limit_up_participation", label: "涨停参与", kind: "pct" },
  { key: "broken_board_participation", label: "炸板参与", kind: "pct" },
  { key: "limit_down_participation", label: "跌停参与", kind: "pct" },
  { key: "top_sector", label: "偏好板块", kind: "text" },
  { key: "top_sector_share", label: "偏好板块占比", kind: "pct" },
];

function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function formatMetric(value: unknown, kind: string): string {
  if (kind === "text") {
    return typeof value === "string" && value.trim() ? value : "—";
  }
  const num = finiteNumber(value);
  if (num === null) return "—";
  if (kind === "pct") return `${(num * 100).toFixed(1)}%`;
  if (kind === "int") return String(Math.round(num));
  if (kind === "ratio") return `${num.toFixed(2)}×`;
  return num.toFixed(2);
}

/** 把 metrics JSON 转成只读指标行；缺失值写 `—`。 */
export function styleMetricRows(metrics: Record<string, unknown> | null | undefined): StyleMetricRow[] {
  if (!metrics) return [];
  const rows: StyleMetricRow[] = [];
  for (const spec of METRIC_SPECS) {
    if (!(spec.key in metrics)) continue;
    rows.push({
      key: spec.key,
      label: spec.label,
      value: formatMetric(metrics[spec.key], spec.kind),
    });
  }
  return rows;
}

export function styleModeLabel(mode: string | null | undefined): string {
  if (!mode) return "未知";
  return MODE_LABELS[mode] ?? mode;
}

export function styleStatusLabel(status: string | null | undefined): string {
  if (!status) return "未知";
  return STATUS_LABELS[status] ?? status;
}

export function styleSimilarityStatusLabel(status: string | null | undefined): string {
  if (!status) return "未知";
  return SIMILARITY_LABELS[status] ?? status;
}

export function styleConfidenceLabel(confidence: number | null | undefined): string {
  const num = finiteNumber(confidence);
  if (num === null) return "—";
  if (num >= 0.8) return "高";
  if (num >= 0.5) return "中";
  return "低";
}

export function styleDeclaredText(declared: StyleDeclaredShape | null | undefined): string {
  if (!declared || !declared.declared) return "尚未声明可评估风格";
  const labels = declared.labels ?? [];
  const keywords = declared.keywords ?? [];
  if (labels.length === 0 && keywords.length === 0) return "尚未声明可评估风格";
  const labelText = labels.join("、");
  const keywordText = keywords.length > 0 ? `（关键词：${keywords.join("、")}）` : "";
  return `${labelText}${keywordText}`;
}

/**
 * 导师相似度展示：只有服务端确认可靠映射且已计算时才给百分比；
 * 其余状态一律只给中文状态说明，不猜测、不补 0。
 */
export function styleMentorSimilarityText(mentor: StyleMentorShape | null | undefined): string {
  if (!mentor) return "暂无导师基准信息";
  if (mentor.status === "computed" && finiteNumber(mentor.similarity) !== null) {
    return `${(Number(mentor.similarity) * 100).toFixed(0)}%`;
  }
  const label = styleSimilarityStatusLabel(mentor.status);
  return mentor.status === "not_applicable" ? `${label}（自创/混合模式不以此为主指标）` : label;
}

export function styleScoreText(value: number | null | undefined): string {
  const num = finiteNumber(value);
  if (num === null) return "—";
  return num.toFixed(2);
}

export function styleRatioText(value: number | null | undefined): string {
  const num = finiteNumber(value);
  if (num === null) return "—";
  return `${(num * 100).toFixed(0)}%`;
}
