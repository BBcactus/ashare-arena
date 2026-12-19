import type {
  ModelChoice,
  ModelChoiceGroup,
  ModelSelectionResult,
} from "@/lib/agent-types";

export interface ModelSection {
  key: string;
  title: string;
  options: ModelChoice[];
}

/** 把后端广告目录收成可渲染分组：保留 provider 分组，平铺项补一组（无标题）。 */
export function modelSections(view: ModelSelectionResult | undefined): ModelSection[] {
  if (!view) return [];
  const groups: ModelChoiceGroup[] = Array.isArray(view.groups) ? view.groups : [];
  const models: ModelChoice[] = Array.isArray(view.models) ? view.models : [];
  const sections: ModelSection[] = groups.map((group, index) => ({
    key: `group:${group.group || group.name || index}`,
    title: group.name || group.group || "",
    options: group.options ?? [],
  }));
  const covered = new Set(
    groups.flatMap((group) => (group.options ?? []).map((option) => option.value)),
  );
  const rest = models.filter((model) => !covered.has(model.value));
  if (rest.length > 0) {
    sections.push({ key: "flat", title: "", options: rest });
  }
  return sections;
}

/** 头部按钮文案：显示当前生效/已选模型；未知/不支持不冒充模型名。 */
export function modelPickerLabel(
  view: ModelSelectionResult | undefined,
  loading = false,
  loadFailed = false,
): string {
  if (loading) return "模型…";
  if (loadFailed || !view) return "模型";
  const name = view.effective?.name?.trim();
  if (name) return name;
  if (view.status === "unknown") return "模型未知";
  if (view.status === "unsupported") return "模型不可用";
  return "模型";
}

/** 来源标签：区分空闲预检与对话握手观测（未观测不显示假来源）。 */
export function modelSourceNote(view: ModelSelectionResult | undefined): string {
  if (!view) return "";
  if (view.observed_source === "preflight_session_options") return "执行端预检";
  if (view.observed_source === "turn_session") return "对话握手";
  return "";
}

/** 只有认领方 listener 上报了预检能力位才给刷新入口（不支持的执行端不伪造）。 */
export function canRefreshModelCatalog(
  view: ModelSelectionResult | undefined,
): boolean {
  return Boolean(view?.preflight_supported);
}

/** 刷新按钮进度文案：已登记待回执或正在提交都显示预检中。 */
export function modelRefreshLabel(
  view: ModelSelectionResult | undefined,
  submitting = false,
): string {
  return view?.refresh_pending || submitting ? "预检中" : "刷新";
}

/** 选项右侧状态：区分运行中观测值与下一轮才生效的选中值。 */
export function modelChoiceNote(
  view: ModelSelectionResult,
  choice: ModelChoice,
): string {
  const selected = view.selected_value === choice.value;
  const observed = view.observed_current?.value === choice.value;
  if (selected && !view.selection_valid) return "已失效";
  if (selected && (view.pending || !observed)) return "下一轮生效";
  if (observed && !selected) return "运行中";
  return "";
}
