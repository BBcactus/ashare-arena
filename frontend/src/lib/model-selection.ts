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

/** 当前是跟随本地默认还是 owner 显式覆盖（兼容旧响应缺失 mode 时按 selected_value 推断）。 */
export function modelSelectionMode(
  view: ModelSelectionResult | undefined,
): "follow_local" | "override" {
  if (view?.mode === "follow_local" || view?.mode === "override") return view.mode;
  return view?.selected_value ? "override" : "follow_local";
}

/** 选择器内的模式说明：显式区分「跟随本地默认」与「已覆盖本地默认」。 */
export function modelModeLabel(view: ModelSelectionResult | undefined): string {
  if (!view) return "";
  return modelSelectionMode(view) === "override" ? "已覆盖本地默认" : "跟随本地默认";
}

/** 模式行右侧值：覆盖显示覆盖值，跟随显示本地观测当前值（两者不混写）。 */
export function modelModeDetail(view: ModelSelectionResult | undefined): string {
  if (!view) return "";
  if (modelSelectionMode(view) === "override") {
    const name = view.selected?.name?.trim() || view.selected_value?.trim() || "";
    const observed = view.supported ? view.observed_current?.name?.trim() : undefined;
    if (name && observed && view.observed_current?.value !== view.selected_value) {
      return `覆盖为 ${name} · 本地当前 ${observed}`;
    }
    return name ? `覆盖为 ${name}` : "覆盖";
  }
  if (!view.supported) return "";
  const observed = view.observed_current?.name?.trim();
  return observed ? `本地当前 ${observed}` : "";
}

/** 只有存在 owner 覆盖时才显示清除/恢复入口。 */
export function canClearModelOverride(view: ModelSelectionResult | undefined): boolean {
  return Boolean(view && modelSelectionMode(view) === "override");
}

/** 覆盖失效时的可操作中文错误（后端结构化 override_error 优先，旧响应兜底）。 */
export function modelOverrideErrorMessage(view: ModelSelectionResult | undefined): string {
  const message = view?.override_error?.message?.trim();
  if (message) return message;
  if (view && modelSelectionMode(view) === "override" && !view.selection_valid) {
    return "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认";
  }
  return "";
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
