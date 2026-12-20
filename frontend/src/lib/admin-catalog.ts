/**
 * 管理后台统一检索目录（纯函数，不发请求）：
 * 把「页面 / 配置项 key / 数据接口端点」汇成同一份可搜索条目，
 * 让 owner 在任意后台页都能按名称、key、说明直达目标并高亮定位。
 *
 * 权限过滤由调用方先做（没有 `config:param:read` 就不传 configEntries，
 * 没有 `datasource:endpoint:read` 就不传 datasources），这里再兜底过滤 `superAdminOnly`。
 */
import type { AdminConfigEntry, AdminDatasourceItem } from "./admin-api";

export interface CatalogNavItem {
  to: string;
  label: string;
  group: string;
  description: string;
  plans?: string[];
  keywords?: string[];
  superAdminOnly?: boolean;
}

export interface CatalogConfigLabels {
  [key: string]: { name: string; description: string };
}

export interface AdminCatalogInput {
  nav: CatalogNavItem[];
  superAdmin: boolean;
  configLabels: CatalogConfigLabels;
  configGroupLabels?: Record<string, string>;
  configEntries?: AdminConfigEntry[];
  datasources?: AdminDatasourceItem[];
}

export interface AdminCatalogHit {
  id: string;
  group: "页面" | "配置项" | "数据接口";
  title: string;
  subtitle: string;
  to: string;
  searchText: string;
}

export function normalizeSearchText(
  ...parts: Array<string | null | undefined>
): string {
  return parts.filter(Boolean).join(" ").toLowerCase();
}

/** 空白分词（全角空格也算分隔）；全小写，空查询返回空数组。 */
export function tokenizeQuery(query: string): string[] {
  return query
    .toLowerCase()
    .split(/[\s\u3000]+/)
    .filter(Boolean);
}

/** 所有词都命中才算匹配（AND），避免「竞价 开关」只命中一个词的结果混进来。 */
export function matchesTokens(haystack: string, tokens: string[]): boolean {
  return tokens.every((token) => haystack.includes(token));
}

function configHaystack(
  entry: AdminConfigEntry,
  labels: CatalogConfigLabels,
  groupLabels?: Record<string, string>
): string {
  const meta = labels[entry.key];
  return normalizeSearchText(
    entry.key,
    meta?.name,
    meta?.description,
    entry.description,
    entry.group,
    groupLabels?.[entry.group],
    entry.scope,
    "配置 配置项 参数 可调参数 配置中心"
  );
}

/** 配置项检索：key / 中文名 / 说明 / 分组 / 作用域任一命中。 */
export function filterConfigEntries(
  entries: AdminConfigEntry[],
  query: string,
  labels: CatalogConfigLabels,
  groupLabels?: Record<string, string>
): AdminConfigEntry[] {
  const tokens = tokenizeQuery(query);
  if (tokens.length === 0) return entries;
  return entries.filter((entry) =>
    matchesTokens(configHaystack(entry, labels, groupLabels), tokens)
  );
}

function datasourceHaystack(item: AdminDatasourceItem): string {
  return normalizeSearchText(
    item.id,
    item.kind,
    item.description,
    item.source_label,
    item.source,
    item.note,
    item.job_names.join(" "),
    Object.values(item.config_keys).join(" "),
    item.effective.enabled ? "已启用 启用 运行中 开启" : "已暂停 暂停 关闭",
    item.defaults.enabled ? "默认开 默认启用" : "默认关 默认关闭",
    "数据接口 采集 采集开关 端点 接口 数据源 调度 频率 开关"
  );
}

/** 数据接口检索：端点 id / 功能模块 / 说明 / 备注 / 数据源 / 状态任一命中。 */
export function filterDatasourceItems(
  items: AdminDatasourceItem[],
  query: string
): AdminDatasourceItem[] {
  const tokens = tokenizeQuery(query);
  if (tokens.length === 0) return items;
  return items.filter((item) =>
    matchesTokens(datasourceHaystack(item), tokens)
  );
}

/** 组装统一检索目录：页面 → 配置项（按 key 去重）→ 数据接口端点。 */
export function buildAdminCatalog(input: AdminCatalogInput): AdminCatalogHit[] {
  const hits: AdminCatalogHit[] = [];

  for (const nav of input.nav) {
    if (nav.superAdminOnly && !input.superAdmin) continue;
    hits.push({
      id: `page:${nav.to}`,
      group: "页面",
      title: nav.label,
      subtitle: `${nav.group} · ${nav.description}`,
      to: nav.to,
      searchText: normalizeSearchText(
        nav.label,
        nav.description,
        nav.group,
        nav.to,
        nav.plans?.join(" "),
        nav.keywords?.join(" ")
      ),
    });
  }

  const seenConfigKeys = new Set<string>();
  for (const entry of input.configEntries ?? []) {
    if (seenConfigKeys.has(entry.key)) continue;
    seenConfigKeys.add(entry.key);
    const meta = input.configLabels[entry.key];
    const title = meta?.name ?? entry.key;
    const description = meta?.description ?? entry.description ?? "";
    hits.push({
      id: `config:${entry.key}`,
      group: "配置项",
      title,
      subtitle: [entry.key, description].filter(Boolean).join(" · "),
      to: `/admin/config?q=${encodeURIComponent(entry.key)}&focus=${encodeURIComponent(entry.key)}`,
      searchText: configHaystack(entry, input.configLabels, input.configGroupLabels),
    });
  }

  for (const item of input.datasources ?? []) {
    const state = `${item.effective.enabled ? "已启用" : "已暂停"} · ${
      item.defaults.enabled ? "默认开" : "默认关"
    }`;
    hits.push({
      id: `datasource:${item.id}`,
      group: "数据接口",
      title: item.kind || item.description || item.id,
      subtitle: `${item.id} · ${item.source_label} · ${state}`,
      to: `/admin/datasources?focus=${encodeURIComponent(item.id)}`,
      searchText: datasourceHaystack(item),
    });
  }

  return hits;
}

/** 按关键词过滤目录；空查询返回全部（作为快速入口）。标题命中的排在同组前面。 */
export function searchAdminCatalog(
  hits: AdminCatalogHit[],
  query: string
): AdminCatalogHit[] {
  const tokens = tokenizeQuery(query);
  if (tokens.length === 0) return hits;
  return hits
    .map((hit, index) => ({
      hit,
      index,
      titleRank: tokens.every((token) =>
        hit.title.toLowerCase().includes(token)
      )
        ? 0
        : 1,
    }))
    .filter(({ hit }) => matchesTokens(hit.searchText, tokens))
    .sort((a, b) => a.titleRank - b.titleRank || a.index - b.index)
    .map(({ hit }) => hit);
}
